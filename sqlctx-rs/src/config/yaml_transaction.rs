//! Filesystem protocol shared with Python's recommendation publisher.
//! Lock all parents in path order, then capture the entire YAML snapshot.
//! The pending journal overlays the old generation until its atomic unlink.

use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde::{Deserialize, Serialize};

use crate::error::{Result, SqlctxError::Validation};

const JOURNAL: &str = ".sqlctx-apply.pending";

#[cfg(unix)]
fn current_euid() -> u32 {
    extern "C" {
        fn geteuid() -> u32;
    }
    // SAFETY: geteuid is always safe to call and has no preconditions.
    unsafe { geteuid() }
}

#[cfg(unix)]
const O_NOFOLLOW_FLAG: i32 = {
    #[cfg(all(target_os = "linux", any(target_arch = "aarch64", target_arch = "arm")))]
    {
        0o100000
    }
    #[cfg(all(
        target_os = "linux",
        not(any(target_arch = "aarch64", target_arch = "arm"))
    ))]
    {
        0o400000
    }
    #[cfg(any(
        target_os = "macos",
        target_os = "ios",
        target_os = "freebsd",
        target_os = "openbsd",
        target_os = "netbsd"
    ))]
    {
        0x0100
    }
    #[cfg(not(any(
        target_os = "linux",
        target_os = "macos",
        target_os = "ios",
        target_os = "freebsd",
        target_os = "openbsd",
        target_os = "netbsd"
    )))]
    {
        0
    }
};

fn open_read_nofollow(path: &Path) -> io::Result<File> {
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        if O_NOFOLLOW_FLAG != 0 {
            opts.custom_flags(O_NOFOLLOW_FLAG);
        }
    }
    opts.open(path)
}

fn read_bytes_nofollow(path: &Path) -> Result<Vec<u8>> {
    let mut file = open_read_nofollow(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() {
        return Err(Validation(format!(
            "Not a regular file: {}",
            path.display()
        )));
    }
    let mut buf = Vec::new();
    file.read_to_end(&mut buf)?;
    Ok(buf)
}

fn read_string_nofollow(path: &Path) -> Result<String> {
    let bytes = read_bytes_nofollow(path)?;
    String::from_utf8(bytes)
        .map_err(|e| Validation(format!("Invalid UTF-8 in {}: {e}", path.display())))
}

pub(super) fn is_yaml(path: &Path) -> bool {
    path.extension()
        .and_then(|s| s.to_str())
        .is_some_and(|s| s.eq_ignore_ascii_case("yaml") || s.eq_ignore_ascii_case("yml"))
}

struct Locks {
    _handles: Vec<File>,
    #[cfg(windows)]
    absent: Vec<PathBuf>,
}

impl Locks {
    fn acquire(dirs: BTreeSet<PathBuf>, shared: bool) -> Result<Self> {
        let mut locks = Self {
            _handles: Vec::new(),
            #[cfg(windows)]
            absent: Vec::new(),
        };
        #[cfg(windows)]
        let dirs = {
            // Match pathlib.WindowsPath's case-insensitive component order.
            let mut dirs: Vec<_> = dirs.into_iter().collect();
            dirs.sort_by_cached_key(|path| PathBuf::from(path.to_string_lossy().to_lowercase()));
            dirs
        };
        for dir in dirs {
            #[cfg(windows)]
            let handle = {
                let path = dir.join(".sqlctx.lock");
                if path.is_symlink() {
                    return Err(Validation(format!("Invalid lock file {}", path.display())));
                }
                match OpenOptions::new()
                    .read(true)
                    .write(!shared)
                    .create(!shared)
                    .truncate(false)
                    .open(&path)
                {
                    Ok(file) => file,
                    Err(e) if shared && e.kind() == io::ErrorKind::NotFound => {
                        locks.absent.push(path);
                        continue;
                    }
                    Err(e) => return Err(e.into()),
                }
            };
            #[cfg(not(windows))]
            let handle = File::open(&dir)?;
            if shared {
                handle.lock_shared()?;
            } else {
                handle.lock()?;
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                let current = dir.metadata()?;
                let locked = handle.metadata()?;
                if current.dev() != locked.dev() || current.ino() != locked.ino() {
                    return Err(Validation(format!(
                        "Directory changed during lock: {}",
                        dir.display()
                    )));
                }
            }
            locks._handles.push(handle);
        }
        Ok(locks)
    }

    fn verify(&self) -> Result<()> {
        #[cfg(windows)]
        for path in &self.absent {
            if path.try_exists()? {
                return Err(Validation("Project changed while reading, retry".into()));
            }
        }
        Ok(())
    }
}

#[derive(Serialize, Deserialize)]
struct Journal {
    version: u8,
    files: Vec<Change>,
}

#[derive(Serialize, Deserialize, Clone)]
struct Change {
    path: String,
    original: String,
    rendered: String,
}

fn pending(paths: &BTreeSet<PathBuf>, root: Option<&Path>) -> Result<BTreeMap<PathBuf, Change>> {
    let mut changes = BTreeMap::new();
    let mut visited = BTreeSet::new();
    #[cfg(unix)]
    let euid = current_euid();
    for path in paths {
        for dir in path.ancestors().skip(1) {
            // Writers must detect a parent transaction involving any of their
            // files, but a journal outside the requested root is never theirs
            // to finish. Readers may overlay just the requested subset.
            let outside_root = root.is_some_and(|boundary| !dir.starts_with(boundary));
            if root.is_none() || outside_root {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::MetadataExt;
                    match fs::metadata(dir) {
                        Ok(dir_meta) => {
                            let foreign = dir_meta.uid() != euid;
                            let world_writable = (dir_meta.mode() & 0o002) != 0;
                            if foreign && (world_writable || dir.parent().is_none()) {
                                break;
                            }
                        }
                        Err(_) => break,
                    }
                }
            }
            if !visited.insert(dir) {
                break;
            }
            let journal = dir.join(JOURNAL);
            let mut file = match open_read_nofollow(&journal) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => {
                    // On Unix, O_NOFOLLOW returns ELOOP on symlinks.
                    #[cfg(unix)]
                    if e.raw_os_error() == Some(40) || e.raw_os_error() == Some(62) {
                        return Err(Validation(format!(
                            "Invalid pending journal {}",
                            journal.display()
                        )));
                    }
                    return Err(e.into());
                }
                Ok(file) => file,
            };
            let meta = file.metadata()?;
            if !meta.is_file() {
                return Err(Validation(format!(
                    "Invalid pending journal {}",
                    journal.display()
                )));
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                if meta.uid() != euid {
                    continue;
                }
            }
            let mut bytes = Vec::new();
            file.read_to_end(&mut bytes)?;
            let data: Journal = match serde_json::from_slice(&bytes) {
                Ok(data) => data,
                Err(_) if outside_root => continue,
                Err(e) => {
                    return Err(Validation(format!(
                        "Invalid pending journal {}: {e}",
                        journal.display()
                    )))
                }
            };
            if outside_root
                && !data
                    .files
                    .iter()
                    .any(|change| paths.contains(&dir.join(&change.path)))
            {
                continue;
            }
            if data.version != 1 || data.files.is_empty() {
                return Err(Validation(format!(
                    "Invalid pending journal {}",
                    journal.display()
                )));
            }
            for change in data.files {
                let rel = Path::new(&change.path);
                if !is_yaml(rel) || !rel.components().all(|p| matches!(p, Component::Normal(_))) {
                    return Err(Validation(format!(
                        "Invalid pending path in {}",
                        journal.display()
                    )));
                }
                // Always select targets from the caller's file list. No I/O
                // may be initiated by an entry supplied by a journal.
                let target = dir.join(rel);
                if !paths.contains(&target) && root != Some(dir) {
                    continue;
                }
                if root.is_some_and(|r| r != dir) || !paths.contains(&target) {
                    return Err(Validation(format!(
                        "Retry the interrupted apply at {} with all original files",
                        dir.display()
                    )));
                }
                if changes.insert(target, change).is_some() {
                    return Err(Validation(format!(
                        "Overlapping pending updates in {}",
                        journal.display()
                    )));
                }
            }
        }
    }
    Ok(changes)
}

fn read_document(path: &Path, pending: Option<&Change>) -> Result<String> {
    let text = read_string_nofollow(path)?;
    let Some(change) = pending else {
        return Ok(text);
    };
    if text != change.original && text != change.rendered {
        return Err(Validation(format!(
            "{} changed during interrupted apply. Reconcile edits and retry apply.",
            path.display()
        )));
    }
    Ok(change.original.clone())
}

pub(super) fn snapshot(paths: &[PathBuf]) -> Result<BTreeMap<PathBuf, String>> {
    let resolved = paths
        .iter()
        .map(fs::canonicalize)
        .collect::<io::Result<Vec<_>>>()?;
    let parents = resolved
        .iter()
        .filter_map(|p| p.parent().map(Path::to_owned))
        .collect();
    let locks = Locks::acquire(parents, true)?;
    let pending = pending(&resolved.iter().cloned().collect(), None)?;
    let mut result = BTreeMap::new();
    for (path, actual) in paths.iter().zip(resolved) {
        result.insert(path.clone(), read_document(&actual, pending.get(&actual))?);
    }
    locks.verify()?;
    Ok(result)
}

/// A locked recommendation plan. Only caller-generated content is published,
/// including on retries after a process died partway through a batch.
pub struct YamlBatch {
    _locks: Locks,
    dry_run: bool,
    root: PathBuf,
    files: BTreeMap<PathBuf, String>,
    pending: BTreeMap<PathBuf, Change>,
}

fn targets(path: &Path) -> Result<BTreeSet<PathBuf>> {
    let paths = if path.is_dir() {
        super::loader::walkdir(path)?
    } else {
        vec![path.to_owned()]
    };
    let files: BTreeSet<_> = paths.into_iter().filter(|p| is_yaml(p)).collect();
    if files.is_empty() {
        return Err(Validation(format!(
            "No YAML model files found under {}",
            path.display()
        )));
    }
    for file in &files {
        if !file.symlink_metadata()?.is_file() || file.canonicalize()? != *file {
            return Err(Validation(format!(
                "Not a regular model file: {}",
                file.display()
            )));
        }
    }
    Ok(files)
}

impl YamlBatch {
    pub fn open(path: &Path, dry_run: bool) -> Result<Self> {
        if path.is_symlink() {
            return Err(Validation(format!("Refusing symlink {}", path.display())));
        }
        let path = path.canonicalize()?;
        let root = if path.is_dir() {
            &path
        } else {
            path.parent().unwrap()
        };
        let paths = targets(&path)?;
        let mut dirs = BTreeSet::from([root.to_owned()]);
        for file in &paths {
            dirs.extend(
                file.ancestors()
                    .skip(1)
                    .take_while(|p| p.starts_with(root))
                    .map(Path::to_owned),
            );
        }
        let locks = Locks::acquire(dirs, dry_run)?;
        if targets(&path)? != paths {
            return Err(Validation(
                "Model files changed while waiting, retry apply".into(),
            ));
        }
        let pending = pending(&paths, (!dry_run).then_some(root))?;
        let mut files = BTreeMap::new();
        for file in paths {
            // Only a retrying writer may use the physical, partially
            // published state. Dry runs plan against the reader's view.
            let overlay = if dry_run { pending.get(&file) } else { None };
            let text = read_document(&file, overlay)?;
            files.insert(file, text);
        }
        locks.verify()?;
        Ok(Self {
            _locks: locks,
            dry_run,
            root: root.to_owned(),
            files,
            pending,
        })
    }

    pub fn files(&self) -> &BTreeMap<PathBuf, String> {
        &self.files
    }

    pub fn publish(self, updates: BTreeMap<PathBuf, String>) -> Result<()> {
        if self.dry_run {
            return Err(Validation("Cannot publish a dry run".into()));
        }
        if !self.pending.is_empty() {
            // Never overwrite a previous decision. A retry may acknowledge
            // already completed writes or regenerate missing additions.
            if updates.keys().any(|file| !self.pending.contains_key(file)) {
                return Err(Validation(
                    "Retry the interrupted apply with the original recommendations first".into(),
                ));
            }
            for (file, change) in &self.pending {
                let proposed = updates.get(file).unwrap_or(&self.files[file]);
                if !includes_additions(change, proposed)? {
                    return Err(Validation(format!(
                        "Retry the interrupted apply with the original recommendations for {}",
                        file.display()
                    )));
                }
            }
        } else if updates.is_empty() {
            return Ok(());
        }
        let mut changes = Vec::new();
        for (file, rendered) in &updates {
            let original = self
                .files
                .get(file)
                .ok_or_else(|| Validation("Unknown model path".into()))?;
            let path = file
                .strip_prefix(&self.root)
                .unwrap()
                .to_str()
                .ok_or_else(|| Validation("Model paths must be UTF-8".into()))?;
            #[cfg(windows)]
            let path = path.replace('\\', "/");
            changes.push(Change {
                path: path.to_owned(),
                original: original.clone(),
                rendered: rendered.clone(),
            });
        }

        let marker = self.root.join(JOURNAL);
        let multi_file = updates.len() > 1 || !self.pending.is_empty();
        if multi_file && self.pending.is_empty() {
            let bytes = serde_json::to_vec(&Journal {
                version: 1,
                files: changes,
            })
            .map_err(|e| Validation(e.to_string()))?;
            replace(&marker, &bytes, None)?;
        } else if !self.pending.is_empty() {
            // Update the pending journal before writing if retry regenerated
            // bytes differ (e.g. after an unrelated edit), preventing reader
            // lockout on a crash mid-retry.
            let needs_journal_update = self.pending.iter().any(|(file, change)| {
                updates
                    .get(file)
                    .is_some_and(|proposed| proposed != &change.rendered)
            });
            if needs_journal_update {
                let current_marker = read_string_nofollow(&marker)?;
                let updated_files: Vec<Change> = self
                    .pending
                    .iter()
                    .map(|(file, change)| Change {
                        path: change.path.clone(),
                        original: change.original.clone(),
                        rendered: updates
                            .get(file)
                            .cloned()
                            .unwrap_or_else(|| change.rendered.clone()),
                    })
                    .collect();
                let bytes = serde_json::to_vec(&Journal {
                    version: 1,
                    files: updated_files,
                })
                .map_err(|e| Validation(e.to_string()))?;
                replace(&marker, &bytes, Some(&current_marker))?;
            }
        }

        // Track completed writes so a mid-batch failure rolls back previously
        // written files (TLA+ RecommendationApply::Rollback).
        let mut written: Vec<(&PathBuf, &String, &String)> = Vec::new();
        let publish_result: Result<()> = (|| {
            for (file, rendered) in &updates {
                let expected = &self.files[file];
                replace(file, rendered.as_bytes(), Some(expected))?;
                written.push((file, expected, rendered));
            }
            for file in updates.keys().chain(self.pending.keys()) {
                check_file(file, updates.get(file).unwrap_or(&self.files[file]))?;
            }
            Ok(())
        })();

        if let Err(err) = publish_result {
            if self.pending.is_empty() {
                for (file, original, rendered) in written.iter().rev() {
                    let _ = replace(file, original.as_bytes(), Some(rendered));
                }
                if multi_file {
                    let any_still_rendered = updates.iter().any(|(file, rendered)| {
                        read_string_nofollow(file).is_ok_and(|disk| disk == *rendered)
                    });
                    if !any_still_rendered {
                        let _ = fs::remove_file(&marker);
                        let _ = sync_dir(&self.root);
                    }
                }
            }
            return Err(err);
        }

        if multi_file {
            fs::remove_file(marker)?;
            sync_dir(&self.root)?;
        }
        Ok(())
    }
}

fn includes_additions(change: &Change, proposed: &str) -> Result<bool> {
    if change.rendered == proposed {
        return Ok(true);
    }
    // Permit unrelated edits between a crash and retry, but require every
    // newly added definition, including its fields, on the same model.
    fn definitions(text: &str) -> Result<BTreeMap<(String, String), serde_yaml::Value>> {
        let yaml: serde_yaml::Value = serde_yaml::from_str(text)?;
        let mut definitions = BTreeMap::new();
        for model in yaml["models"].as_sequence().into_iter().flatten() {
            for def in model["pre_aggregations"]
                .as_sequence()
                .into_iter()
                .flatten()
            {
                if let (Some(model), Some(name)) = (model["name"].as_str(), def["name"].as_str()) {
                    let key = (model.to_owned(), name.to_owned());
                    if definitions.insert(key, def.clone()).is_some() {
                        return Err(Validation(
                            "Ambiguous pre-aggregations in interrupted apply".into(),
                        ));
                    }
                }
            }
        }
        Ok(definitions)
    }
    let original = definitions(&change.original)?;
    let expected = definitions(&change.rendered)?;
    let current = definitions(proposed)?;
    let mut found = false;
    for (key, value) in expected {
        if original.get(&key) != Some(&value) {
            found = true;
            if current.get(&key) != Some(&value) {
                return Ok(false);
            }
        }
    }
    Ok(found)
}

fn check_file(file: &Path, expected: &str) -> Result<()> {
    if !file.symlink_metadata()?.is_file()
        || file.canonicalize()? != file
        || read_string_nofollow(file)? != expected
    {
        return Err(Validation(format!(
            "Model file changed, review and retry: {}",
            file.display()
        )));
    }
    Ok(())
}

fn sync_dir(dir: &Path) -> io::Result<()> {
    #[cfg(unix)]
    File::open(dir)?.sync_all()?;
    #[cfg(not(unix))]
    let _ = dir;
    Ok(())
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
fn path_to_cstring(path: &Path) -> io::Result<std::ffi::CString> {
    use std::os::unix::ffi::OsStrExt;
    std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "path contains interior NUL"))
}

/// Atomically exchange `a` and `b` where supported by the OS and filesystem.
/// Returns `Ok(true)` if exchanged, `Ok(false)` if unsupported on this platform/FS.
fn try_atomic_exchange(a: &Path, b: &Path) -> io::Result<bool> {
    #[cfg(target_os = "linux")]
    {
        const AT_FDCWD: i32 = -100;
        const RENAME_EXCHANGE: u32 = 2;
        extern "C" {
            fn renameat2(
                olddirfd: i32,
                oldpath: *const std::ffi::c_char,
                newdirfd: i32,
                newpath: *const std::ffi::c_char,
                flags: u32,
            ) -> i32;
        }
        let ca = path_to_cstring(a)?;
        let cb = path_to_cstring(b)?;
        // SAFETY: ca and cb are valid NUL-terminated C strings.
        let rc = unsafe {
            renameat2(
                AT_FDCWD,
                ca.as_ptr(),
                AT_FDCWD,
                cb.as_ptr(),
                RENAME_EXCHANGE,
            )
        };
        if rc == 0 {
            return Ok(true);
        }
        let err = io::Error::last_os_error();
        if matches!(err.raw_os_error(), Some(22 | 38 | 95)) {
            // EINVAL, ENOSYS, EOPNOTSUPP
            return Ok(false);
        }
        return Err(err);
    }
    #[cfg(target_os = "macos")]
    {
        const RENAME_SWAP: u32 = 0x0000_0002;
        extern "C" {
            fn renamex_np(
                from: *const std::ffi::c_char,
                to: *const std::ffi::c_char,
                flags: u32,
            ) -> i32;
        }
        let ca = path_to_cstring(a)?;
        let cb = path_to_cstring(b)?;
        // SAFETY: ca and cb are valid NUL-terminated C strings.
        let rc = unsafe { renamex_np(ca.as_ptr(), cb.as_ptr(), RENAME_SWAP) };
        if rc == 0 {
            return Ok(true);
        }
        let err = io::Error::last_os_error();
        if matches!(err.raw_os_error(), Some(22 | 45 | 78)) {
            // EINVAL, ENOTSUP, ENOSYS
            return Ok(false);
        }
        return Err(err);
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        let _ = (a, b);
        Ok(false)
    }
}

/// Atomically move `stage` to `file` only if `file` does not exist.
/// Returns `Ok(true)` if moved, `Ok(false)` if unsupported on this platform/FS.
fn try_rename_noreplace(stage: &Path, file: &Path) -> io::Result<bool> {
    #[cfg(target_os = "linux")]
    {
        const AT_FDCWD: i32 = -100;
        const RENAME_NOREPLACE: u32 = 1;
        extern "C" {
            fn renameat2(
                olddirfd: i32,
                oldpath: *const std::ffi::c_char,
                newdirfd: i32,
                newpath: *const std::ffi::c_char,
                flags: u32,
            ) -> i32;
        }
        let cs = path_to_cstring(stage)?;
        let cf = path_to_cstring(file)?;
        // SAFETY: cs and cf are valid NUL-terminated C strings.
        let rc = unsafe {
            renameat2(
                AT_FDCWD,
                cs.as_ptr(),
                AT_FDCWD,
                cf.as_ptr(),
                RENAME_NOREPLACE,
            )
        };
        if rc == 0 {
            return Ok(true);
        }
        let err = io::Error::last_os_error();
        if matches!(err.raw_os_error(), Some(22 | 38 | 95)) {
            return Ok(false);
        }
        return Err(err);
    }
    #[cfg(target_os = "macos")]
    {
        const RENAME_EXCL: u32 = 0x0000_0004;
        extern "C" {
            fn renamex_np(
                from: *const std::ffi::c_char,
                to: *const std::ffi::c_char,
                flags: u32,
            ) -> i32;
        }
        let cs = path_to_cstring(stage)?;
        let cf = path_to_cstring(file)?;
        // SAFETY: cs and cf are valid NUL-terminated C strings.
        let rc = unsafe { renamex_np(cs.as_ptr(), cf.as_ptr(), RENAME_EXCL) };
        if rc == 0 {
            return Ok(true);
        }
        let err = io::Error::last_os_error();
        if matches!(err.raw_os_error(), Some(22 | 45 | 78)) {
            return Ok(false);
        }
        return Err(err);
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        let _ = (stage, file);
        Ok(false)
    }
}

fn replace(file: &Path, bytes: &[u8], original: Option<&str>) -> Result<()> {
    replace_with(file, bytes, original, try_atomic_exchange, install_marker)
}

fn install_marker(stage: &Path, file: &Path) -> io::Result<()> {
    if !try_rename_noreplace(stage, file)? {
        // Hard linking is also exclusive and atomically exposes complete bytes.
        // On unsupported storage fail before publishing any model changes.
        fs::hard_link(stage, file)?;
        fs::remove_file(stage)?;
    }
    Ok(())
}

fn replace_with(
    file: &Path,
    bytes: &[u8],
    original: Option<&str>,
    mut exchange: impl FnMut(&Path, &Path) -> io::Result<bool>,
    install: impl FnOnce(&Path, &Path) -> io::Result<()>,
) -> Result<()> {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let parent = file.parent().unwrap();
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let (stage, mut handle) = loop {
        let name = format!(
            ".sqlctx-apply-{}-{}.tmp",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        );
        let stage = parent.join(name);
        match options.open(&stage) {
            Ok(handle) => break (stage, handle),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e.into()),
        }
    };
    let mut preserve_stage = false;
    let result = (|| -> Result<()> {
        handle.write_all(bytes)?;
        if original.is_some() {
            let existing = open_read_nofollow(file)?;
            handle.set_permissions(existing.metadata()?.permissions())?;
        }
        handle.sync_all()?;
        drop(handle);
        if let Some(expected) = original {
            if exchange(&stage, file)? {
                // `stage` now points to the previous inode of `file`.
                let previous = read_string_nofollow(&stage);
                if previous.as_deref().ok() != Some(expected) {
                    // Concurrent external edit landed; swap back atomically so
                    // the user's edit survives (TLA+ EditSurvives).
                    if !matches!(exchange(&stage, file), Ok(true)) {
                        preserve_stage = true;
                        return Err(Validation(format!(
                            "Could not restore concurrent edit to {}. Recovery file: {}",
                            file.display(),
                            stage.display()
                        )));
                    }
                    return Err(Validation(format!(
                        "Model file changed, review and retry: {}",
                        file.display()
                    )));
                }
                fs::remove_file(&stage)?;
            } else {
                check_file(file, expected)?;
                fs::rename(&stage, file)?;
            }
        } else {
            install(&stage, file)?;
        }
        Ok(())
    })();
    if result.is_err() && !preserve_stage {
        let _ = fs::remove_file(stage);
    }
    result?;
    sync_dir(parent)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "sqlctx-yaml-tx-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn atomic_exchange_preserves_concurrent_edit_and_rollback_clears_journal() {
        let dir = temp_dir("rollback");
        let f1 = dir.join("a.yml");
        let f2 = dir.join("b.yml");
        fs::write(&f1, "models:\n  - name: a\n").unwrap();
        fs::write(&f2, "models:\n  - name: b\n").unwrap();

        let batch = YamlBatch::open(&dir, false).unwrap();
        let c1 = f1.canonicalize().unwrap();
        let c2 = f2.canonicalize().unwrap();

        // Simulate concurrent user edit on file 2 before publish.
        fs::write(&f2, "models:\n  - name: b_user_edit\n").unwrap();

        let mut updates = BTreeMap::new();
        updates.insert(c1.clone(), "models:\n  - name: a_new\n".to_string());
        updates.insert(c2.clone(), "models:\n  - name: b_new\n".to_string());

        let err = batch.publish(updates).unwrap_err();
        assert!(err.to_string().contains("Model file changed"), "{err}");

        // File 1 must be rolled back, File 2 user edit must survive, and
        // pending journal must be unlinked so readers are never wedged.
        assert_eq!(fs::read_to_string(&f1).unwrap(), "models:\n  - name: a\n");
        assert_eq!(
            fs::read_to_string(&f2).unwrap(),
            "models:\n  - name: b_user_edit\n"
        );
        assert!(!dir.join(JOURNAL).exists());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn bounded_pending_walk_ignores_journal_outside_root() {
        let outer = temp_dir("outer");
        let inner = outer.join("project");
        fs::create_dir_all(&inner).unwrap();
        let f = inner.join("a.yml");
        fs::write(&f, "models:\n  - name: a\n").unwrap();
        // Malformed journal placed in parent directory outside project root.
        fs::write(outer.join(JOURNAL), "not valid json").unwrap();

        // YamlBatch::open bounded at `inner` must not fail on `outer/.sqlctx-apply.pending`.
        let batch = YamlBatch::open(&inner, false).unwrap();
        assert_eq!(batch.files().len(), 1);

        let _ = fs::remove_dir_all(&outer);
    }

    #[test]
    fn failed_restore_preserves_displaced_editor_file() {
        let dir = temp_dir("restore");
        let file = dir.join("a.yml");
        fs::write(&file, "editor save").unwrap();
        let mut displaced = None;
        let result = replace_with(
            &file,
            b"generated",
            Some("original"),
            |stage, dest| {
                if displaced.is_some() {
                    return Err(io::ErrorKind::PermissionDenied.into());
                }
                // Exercise the real filesystem even on targets without exchange.
                let tmp = dir.join("swap");
                fs::rename(dest, &tmp)?;
                fs::rename(stage, dest)?;
                fs::rename(tmp, stage)?;
                displaced = Some(stage.to_path_buf());
                Ok(true)
            },
            install_marker,
        );
        let recovery = displaced.unwrap();
        assert!(result
            .unwrap_err()
            .to_string()
            .contains(recovery.to_str().unwrap()));
        assert_eq!(fs::read_to_string(recovery).unwrap(), "editor save");
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn unsupported_marker_install_keeps_original_snapshot() {
        let dir = temp_dir("unsupported");
        let file = dir.join("a.yml");
        let marker = dir.join(JOURNAL);
        fs::write(&file, "models: []").unwrap();
        let result = replace_with(
            &marker,
            b"complete journal",
            None,
            try_atomic_exchange,
            |stage, destination| {
                assert_eq!(fs::read(stage)?, b"complete journal");
                assert!(!destination.exists());
                Err(io::ErrorKind::Unsupported.into())
            },
        );
        assert!(result.is_err());
        assert!(!marker.exists());
        assert_eq!(
            snapshot(std::slice::from_ref(&file)).unwrap()[&file],
            "models: []"
        );
        fs::remove_dir_all(dir).unwrap();
    }
}
