//! Reuse a bounded global pool of large-stack parser workers. Independent
//! callers parse concurrently up to the pool bound without creating an
//! unbounded number of 16 MiB OS threads.

use std::cell::Cell;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::mpsc::{self, Sender};
use std::sync::{Condvar, Mutex, OnceLock};

use crate::error::{Result, SqlctxError};

type Job = Box<dyn FnOnce() + Send>;

struct WorkerHandle {
    sender: Sender<Job>,
}

struct PoolState {
    idle: Vec<WorkerHandle>,
    total: usize,
    max_workers: usize,
}

struct WorkerPool {
    state: Mutex<PoolState>,
    available: Condvar,
}

impl WorkerPool {
    fn global() -> &'static Self {
        static POOL: OnceLock<WorkerPool> = OnceLock::new();
        POOL.get_or_init(|| {
            let max_workers = std::thread::available_parallelism()
                .map(|count| count.get().clamp(2, 8))
                .unwrap_or(4);
            Self::new(max_workers)
        })
    }

    fn new(max_workers: usize) -> Self {
        Self {
            state: Mutex::new(PoolState {
                idle: Vec::new(),
                total: 0,
                max_workers,
            }),
            available: Condvar::new(),
        }
    }

    fn spawn_worker() -> Result<WorkerHandle> {
        let (sender, receiver) = mpsc::channel::<Job>();
        std::thread::Builder::new()
            .name("sqlctx-parser".into())
            .stack_size(16 * 1024 * 1024)
            .spawn(move || {
                ON_WORKER.set(true);
                for job in receiver {
                    // A malformed input must not kill the reusable worker.
                    let _ = catch_unwind(AssertUnwindSafe(job));
                }
            })
            .map_err(|error| SqlctxError::SqlParse(error.to_string()))?;
        Ok(WorkerHandle { sender })
    }

    fn checkout(&self) -> Result<CheckedOutWorker<'_>> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        loop {
            if let Some(worker) = state.idle.pop() {
                return Ok(CheckedOutWorker {
                    pool: self,
                    worker: Some(worker),
                });
            }
            if state.total < state.max_workers {
                state.total += 1;
                drop(state);
                match Self::spawn_worker() {
                    Ok(worker) => {
                        return Ok(CheckedOutWorker {
                            pool: self,
                            worker: Some(worker),
                        });
                    }
                    Err(error) => {
                        self.release_dead_slot();
                        return Err(error);
                    }
                }
            }
            state = self
                .available
                .wait(state)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
    }

    fn return_worker(&self, worker: WorkerHandle) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state.idle.push(worker);
        self.available.notify_one();
    }

    fn release_dead_slot(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state.total = state.total.saturating_sub(1);
        self.available.notify_one();
    }
}

struct CheckedOutWorker<'a> {
    pool: &'a WorkerPool,
    worker: Option<WorkerHandle>,
}

impl CheckedOutWorker<'_> {
    fn discard(&mut self) {
        if self.worker.take().is_some() {
            self.pool.release_dead_slot();
        }
    }

    fn respawn(&mut self) -> Result<()> {
        self.worker = Some(WorkerPool::spawn_worker()?);
        Ok(())
    }
}

impl Drop for CheckedOutWorker<'_> {
    fn drop(&mut self) {
        if let Some(worker) = self.worker.take() {
            self.pool.return_worker(worker);
        }
    }
}

thread_local! {
    static ON_WORKER: Cell<bool> = const { Cell::new(false) };
}

fn guarded_run<T>(work: impl FnOnce() -> Result<T>) -> Result<T> {
    catch_unwind(AssertUnwindSafe(work))
        .map_err(|_| SqlctxError::SqlParse("Polyglot parser thread panicked".into()))?
}

pub(super) fn run_with_result<T: Send + 'static>(
    work: impl FnOnce() -> Result<T> + Send + 'static,
) -> Result<T> {
    // Nested parser work is already on the large stack. Dispatching it back to
    // the pool could deadlock when all pool slots are busy; running inline avoids
    // wasting a slot and preserves stack protection.
    if ON_WORKER.get() {
        return guarded_run(work);
    }

    run_in_pool(WorkerPool::global(), work)
}

fn run_in_pool<T: Send + 'static>(
    pool: &WorkerPool,
    work: impl FnOnce() -> Result<T> + Send + 'static,
) -> Result<T> {
    let mut handle = pool.checkout()?;
    let (result_tx, result_rx) = mpsc::channel();
    let job: Job = Box::new(move || {
        let _ = result_tx.send(guarded_run(work));
    });

    // No pool lock is held across send or blocking recv. If a checked-out
    // worker disconnected before accepting the job, respawn it and retry once.
    let send_result = handle
        .worker
        .as_ref()
        .expect("checked out worker")
        .sender
        .send(job);
    if let Err(mpsc::SendError(job)) = send_result {
        if let Err(error) = handle.respawn() {
            handle.discard();
            return Err(error);
        }
        if handle
            .worker
            .as_ref()
            .expect("respawned worker")
            .sender
            .send(job)
            .is_err()
        {
            handle.discard();
            return Err(SqlctxError::SqlParse("Parser worker stopped".into()));
        }
    }

    match result_rx.recv() {
        Ok(result) => result,
        Err(_) => {
            handle.discard();
            Err(SqlctxError::SqlParse("Parser worker stopped".into()))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn worker_id() -> std::thread::ThreadId {
        run_with_result(|| Ok(std::thread::current().id())).unwrap()
    }

    #[test]
    fn reuses_worker_after_success_error_and_panic() {
        // Other tests submit work concurrently. Only an isolated pool
        // guarantees the same worker across separate checkouts.
        let pool = WorkerPool::new(1);
        let pool_id = || run_in_pool(&pool, || Ok(std::thread::current().id())).unwrap();
        let id = pool_id();
        assert_ne!(id, std::thread::current().id());
        assert_eq!(pool_id(), id);
        let error =
            run_in_pool::<()>(&pool, || Err(SqlctxError::SqlParse("bad SQL".into()))).unwrap_err();
        assert!(error.to_string().contains("bad SQL"));
        let error = run_in_pool::<()>(&pool, || panic!("parser panic regression")).unwrap_err();
        assert!(error
            .to_string()
            .contains("Polyglot parser thread panicked"));
        assert_eq!(pool_id(), id);
    }

    #[test]
    fn nested_parser_calls_use_current_worker() {
        run_with_result(|| {
            assert_eq!(worker_id(), std::thread::current().id());
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn independent_callers_parse_concurrently() {
        let (started, started_receiver) = mpsc::channel();
        let (release, release_receiver) = mpsc::channel();
        let blocked = std::thread::spawn(move || {
            run_with_result(move || {
                started.send(()).unwrap();
                release_receiver.recv().unwrap();
                Ok(())
            })
        });
        started_receiver
            .recv_timeout(Duration::from_secs(5))
            .unwrap();
        let (finished, finished_receiver) = mpsc::channel();
        let independent = std::thread::spawn(move || {
            let result = super::super::parse_sql_with_dialect(
                "SELECT 1",
                polyglot_sql::DialectType::Generic,
            );
            finished
                .send(result.map(|statements| statements.len()))
                .unwrap();
        });
        let result = finished_receiver.recv_timeout(Duration::from_secs(5));
        // Always unblock the first worker, including when this regression fails.
        release.send(()).unwrap();
        blocked.join().unwrap().unwrap();
        independent.join().unwrap();
        assert_eq!(result.unwrap().unwrap(), 1);
    }

    #[test]
    fn many_caller_threads_share_bounded_worker_pool() {
        let mut ids = std::collections::HashSet::new();
        for _ in 0..24 {
            let tid = std::thread::spawn(worker_id).join().unwrap();
            ids.insert(tid);
        }
        assert!(
            ids.len() <= 8,
            "worker pool should stay bounded (<= 8 workers), saw {}",
            ids.len()
        );
    }
}
