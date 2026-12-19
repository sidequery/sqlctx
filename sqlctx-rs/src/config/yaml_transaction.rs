//! Filesystem protocol shared with Python's recommendation publisher.
//! Lock all parents in path order, then capture the entire YAML snapshot.
//! The pending journal overlays the old generation until its atomic unlink.

use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde::{Deserialize, Serialize};

use crate::error::{Result, SqlctxError::Validation};

const JOURNAL: &str = ".sqlctx-apply.pending";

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

#[derive(Serialize, Deserialize)]
struct Change {
    path: String,
    original: String,
    rendered: String,
}

fn pending(paths: &BTreeSet<PathBuf>, root: Option<&Path>) -> Result<BTreeMap<PathBuf, Change>> {
    let mut changes = BTreeMap::new();
    let mut visited = BTreeSet::new();
    for path in paths {
        for dir in path.ancestors().skip(1) {
            if !visited.insert(dir) {
                break;
            }
            let journal = dir.join(JOURNAL);
            match journal.symlink_metadata() {
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Err(e) => return Err(e.into()),
                Ok(meta) if !meta.is_file() => {
                    return Err(Validation(format!(
                        "Invalid pending journal {}",
                        journal.display()
                    )))
                }
                Ok(_) => {}
            }
            let data: Journal = serde_json::from_slice(&fs::read(&journal)?).map_err(|e| {
                Validation(format!(
                    "Invalid pending journal {}: {e}",
                    journal.display()
                ))
            })?;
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
    let text = fs::read_to_string(path)?;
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
        }
        // Any failure leaves the old generation visible to readers and the
        // original journal available for a cooperating writer to resume.
        for (file, rendered) in &updates {
            replace(file, rendered.as_bytes(), Some(&self.files[file]))?;
        }
        for file in updates.keys().chain(self.pending.keys()) {
            check_file(file, updates.get(file).unwrap_or(&self.files[file]))?;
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
        || fs::read_to_string(file)? != expected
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

fn replace(file: &Path, bytes: &[u8], original: Option<&str>) -> Result<()> {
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
    let result = (|| -> Result<()> {
        handle.write_all(bytes)?;
        if original.is_some() {
            handle.set_permissions(file.metadata()?.permissions())?;
        }
        handle.sync_all()?;
        drop(handle);
        if let Some(expected) = original {
            check_file(file, expected)?;
            fs::rename(&stage, file)?;
        } else {
            // Install the completed journal without replacing a marker
            // that appeared after planning.
            fs::hard_link(&stage, file)?;
            fs::remove_file(&stage)?;
        }
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(stage);
    }
    result?;
    sync_dir(parent)?;
    Ok(())
}
