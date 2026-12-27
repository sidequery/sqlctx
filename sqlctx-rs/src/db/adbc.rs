use adbc_core::{
    options::{AdbcVersion, OptionConnection, OptionDatabase, OptionValue},
    Connection, Database, Driver, Statement, LOAD_FLAG_DEFAULT,
};
use adbc_driver_manager::{ManagedConnection, ManagedDatabase, ManagedDriver};
use arrow_array::{
    Array, BinaryArray, BinaryViewArray, BooleanArray, Date32Array, Date64Array, Decimal128Array,
    Decimal256Array, FixedSizeBinaryArray, Float16Array, Float32Array, Float64Array, Int16Array,
    Int32Array, Int64Array, Int8Array, LargeBinaryArray, LargeStringArray, RecordBatchReader,
    StringArray, StringViewArray, Time32MillisecondArray, Time32SecondArray,
    Time64MicrosecondArray, Time64NanosecondArray, TimestampMicrosecondArray,
    TimestampMillisecondArray, TimestampNanosecondArray, TimestampSecondArray, UInt16Array,
    UInt32Array, UInt64Array, UInt8Array,
};
use arrow_ipc::writer::StreamWriter;
use arrow_schema::{DataType, Schema, TimeUnit};
use chrono::{DateTime, NaiveDate, NaiveTime};
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, Weak};

use crate::core::SemanticGraph;
use crate::error::{Result, SqlctxError};
use crate::sql::{QueryRewriter, SemanticQuery, SqlGenerator};

use super::result::ExecutionResult;
use super::url::ConnectionSpec;

#[derive(Debug, Clone, PartialEq, serde::Serialize)]
#[serde(untagged)]
pub enum AdbcValue {
    Null,
    Bool(bool),
    I64(i64),
    U64(u64),
    F64(f64),
    String(String),
    Bytes(Vec<u8>),
}

#[derive(Debug, Clone, PartialEq)]
pub struct AdbcExecutionResult {
    pub columns: Vec<String>,
    pub rows: Vec<Vec<AdbcValue>>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AdbcArrowIpcResult {
    pub bytes: Vec<u8>,
    pub row_count: usize,
}

#[derive(Clone)]
pub struct AdbcExecutionRequest {
    pub driver: String,
    pub sql: String,
    pub uri: Option<String>,
    pub entrypoint: Option<String>,
    pub database_options: Vec<(OptionDatabase, OptionValue)>,
    pub connection_options: Vec<(OptionConnection, OptionValue)>,
}

fn is_sensitive_option_key(key: &str) -> bool {
    let lower = key.to_ascii_lowercase();
    lower.contains("pass")
        || lower.contains("pwd")
        || lower.contains("secret")
        || lower.contains("token")
        || lower.contains("auth")
        || lower.contains("key")
        || lower.contains("jwt")
        || lower.contains("sig")
        || lower.contains("credential")
        || lower == "uri"
        || lower == "adbc.uri"
}

impl std::fmt::Debug for AdbcExecutionRequest {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let db_opts: Vec<(&str, String)> = self
            .database_options
            .iter()
            .map(|(k, v)| {
                let key = k.as_ref();
                let val = if is_sensitive_option_key(key) {
                    "***".to_string()
                } else {
                    format!("{v:?}")
                };
                (key, val)
            })
            .collect();
        let conn_opts: Vec<(&str, String)> = self
            .connection_options
            .iter()
            .map(|(k, v)| {
                let key = k.as_ref();
                let val = if is_sensitive_option_key(key) {
                    "***".to_string()
                } else {
                    format!("{v:?}")
                };
                (key, val)
            })
            .collect();
        f.debug_struct("AdbcExecutionRequest")
            .field("driver", &self.driver)
            .field("sql", &self.sql)
            .field("uri", &self.uri.as_deref().map(ConnectionSpec::redact_url))
            .field("entrypoint", &self.entrypoint)
            .field("database_options", &db_opts)
            .field("connection_options", &conn_opts)
            .finish()
    }
}

/// Pure Rust ADBC executor for semantic queries.
///
/// Drivers are loaded by the ADBC driver manager. Drivers installed with
/// `dbc install <driver>` are found through the manager's normal manifest
/// search paths.
pub struct AdbcExecutor {
    pub spec: ConnectionSpec,
    database: ManagedDatabase,
    connection: ManagedConnection,
}

impl AdbcExecutor {
    pub fn connect(spec: ConnectionSpec) -> Result<Self> {
        let entrypoint = spec.entrypoint.clone();
        let mut driver = load_managed_driver(
            &spec.driver,
            entrypoint.as_deref(),
            spec.adbc_version,
            spec.load_flags,
            spec.additional_search_paths.clone(),
        )
        .map_err(|err| {
            SqlctxError::Database(format!(
                "failed to load ADBC driver '{}' through the dbc/ADBC registry. \
                 Install the driver with `dbc install {}` and make sure the ADBC driver \
                 manager search path can see it. Underlying error: {err}",
                spec.driver, spec.driver
            ))
        })?;

        let options = connection_spec_database_options(&spec);
        let database = if options.is_empty() {
            driver.new_database()
        } else {
            driver.new_database_with_opts(options)
        }?;
        let connection = database.new_connection()?;

        Ok(Self {
            spec,
            database,
            connection,
        })
    }

    pub fn connect_url(url: &str) -> Result<Self> {
        Self::connect(ConnectionSpec::from_url(url)?)
    }

    /// Execute SQL and return an Arrow record batch reader.
    pub fn execute_sql(&mut self, sql: &str) -> Result<ExecutionResult> {
        let mut statement = self.connection.new_statement()?;
        statement.set_sql_query(sql)?;
        let mut reader = statement.execute()?;
        let schema = reader.schema();
        let mut batches = Vec::new();
        for batch in &mut reader {
            batches.push(batch?);
        }
        Ok(ExecutionResult::new(sql.to_string(), schema, batches))
    }

    /// Execute a SQL statement that does not return a result set.
    pub fn execute_update(&mut self, sql: &str) -> Result<Option<i64>> {
        let mut statement = self.connection.new_statement()?;
        statement.set_sql_query(sql)?;
        Ok(statement.execute_update()?)
    }

    /// Generate SQL from a semantic query and execute it through ADBC.
    pub fn execute_semantic_query(
        &mut self,
        graph: &SemanticGraph,
        query: &SemanticQuery,
    ) -> Result<ExecutionResult> {
        let sql = SqlGenerator::new(graph).generate(query)?;
        self.execute_sql(&sql)
    }

    /// Rewrite SQL through the semantic graph, then execute the rewritten SQL.
    pub fn rewrite_and_execute(
        &mut self,
        graph: &SemanticGraph,
        sql: &str,
    ) -> Result<ExecutionResult> {
        let rewritten = QueryRewriter::new(graph).rewrite(sql)?;
        self.execute_sql(&rewritten)
    }

    /// Return an ADBC metadata stream for catalogs, schemas, tables, and columns.
    pub fn get_objects(
        &self,
        depth: adbc_core::options::ObjectDepth,
    ) -> Result<Box<dyn RecordBatchReader + Send + '_>> {
        Ok(Box::new(
            self.connection
                .get_objects(depth, None, None, None, None, None)?,
        ))
    }

    /// Get the Arrow schema for a table.
    pub fn get_table_schema(
        &self,
        catalog: Option<&str>,
        db_schema: Option<&str>,
        table_name: &str,
    ) -> Result<Schema> {
        Ok(self
            .connection
            .get_table_schema(catalog, db_schema, table_name)?)
    }

    /// Keep a reference to the ADBC database handle for advanced callers.
    pub fn database(&self) -> &ManagedDatabase {
        &self.database
    }
}

/// Candidate driver names to try, in priority order.
///
/// `dbc`/ADBC driver manifests are commonly registered under a short name
/// (e.g. `duckdb`), while the conventional shared library follows the
/// `adbc_driver_<name>` naming convention. Try both so a driver resolves
/// regardless of which scheme the local registry uses. Explicit library paths
/// are passed through untouched.
fn driver_name_candidates(driver: &str) -> Vec<String> {
    let mut names = vec![driver.to_string()];
    if let Some(short) = driver.strip_prefix("adbc_driver_") {
        if !short.is_empty() {
            names.push(short.to_string());
        }
    } else if !driver.contains('/')
        && !driver.contains('\\')
        && !driver.ends_with(".so")
        && !driver.ends_with(".dylib")
        && !driver.ends_with(".dll")
    {
        names.push(format!("adbc_driver_{driver}"));
    }
    names
}

fn load_managed_driver(
    driver: &str,
    entrypoint: Option<&str>,
    adbc_version: AdbcVersion,
    load_flags: adbc_core::LoadFlags,
    additional_search_paths: Option<Vec<PathBuf>>,
) -> std::result::Result<ManagedDriver, adbc_core::error::Error> {
    let entrypoint_bytes = entrypoint.map(str::as_bytes);
    let mut versions = vec![adbc_version];
    if !matches!(adbc_version, AdbcVersion::V100) {
        versions.push(AdbcVersion::V100);
    }

    let mut last_err: Option<adbc_core::error::Error> = None;
    for name in driver_name_candidates(driver) {
        for &version in &versions {
            match ManagedDriver::load_from_name(
                &name,
                entrypoint_bytes,
                version,
                load_flags,
                additional_search_paths.clone(),
            ) {
                Ok(driver) => return Ok(driver),
                Err(err) => last_err = Some(err),
            }
        }
    }
    Err(last_err.expect("at least one driver candidate is always attempted"))
}

fn adbc_error(context: &str, err: impl std::fmt::Display) -> SqlctxError {
    SqlctxError::InvalidConfig(format!("{context}: {err}"))
}

pub fn is_duckdb_driver(driver: &str, entrypoint: Option<&str>) -> bool {
    driver.to_ascii_lowercase().contains("duckdb")
        || entrypoint
            .map(|entrypoint| entrypoint.to_ascii_lowercase().contains("duckdb"))
            .unwrap_or(false)
}

fn has_database_option(options: &[(OptionDatabase, OptionValue)], key: &str) -> bool {
    options.iter().any(|(option, _)| option.as_ref() == key)
}

fn database_options_with_uri(
    driver: &str,
    entrypoint: Option<&str>,
    uri: Option<String>,
    mut database_options: Vec<(OptionDatabase, OptionValue)>,
) -> Vec<(OptionDatabase, OptionValue)> {
    let Some(uri) = uri else {
        return database_options;
    };

    if is_duckdb_driver(driver, entrypoint) {
        if !has_database_option(&database_options, "path") {
            database_options.push((
                OptionDatabase::Other("path".to_string()),
                OptionValue::String(uri),
            ));
        }
    } else if !has_database_option(&database_options, OptionDatabase::Uri.as_ref()) {
        database_options.push((OptionDatabase::Uri, OptionValue::String(uri)));
    }

    database_options
}

fn connection_spec_database_options(spec: &ConnectionSpec) -> Vec<(OptionDatabase, OptionValue)> {
    let options = spec
        .database_options
        .iter()
        .map(|(key, value)| (database_option_key(key), OptionValue::String(value.clone())))
        .collect();
    database_options_with_uri(
        &spec.driver,
        spec.entrypoint.as_deref(),
        spec.uri.clone(),
        options,
    )
}

fn database_option_key(key: &str) -> OptionDatabase {
    match key {
        "uri" | "adbc.uri" => OptionDatabase::Uri,
        "username" | "user" | "adbc.username" => OptionDatabase::Username,
        "password" | "adbc.password" => OptionDatabase::Password,
        other => OptionDatabase::Other(other.to_string()),
    }
}

/// One cancellation handle per query. A weak reference avoids extending the
/// driver lifetime if the response body outlives the producer.
#[derive(Clone, Default)]
pub struct AdbcCancellation {
    state: Arc<Mutex<CancellationState>>,
}

#[derive(Default)]
struct CancellationState {
    cancelled: bool,
    connection: Weak<ManagedConnection>,
}

impl AdbcCancellation {
    /// Interrupt a pending read on an ADBC 1.1 driver. Run on a blocking
    /// thread as cancellation can itself wait on the driver.
    pub fn cancel(&self) {
        let connection = {
            let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
            state.cancelled = true;
            std::mem::take(&mut state.connection).upgrade()
        };
        if let Some(connection) = connection {
            let _ = connection.as_ref().clone().cancel();
        }
    }

    pub fn is_cancelled(&self) -> bool {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .cancelled
    }

    fn check(&self) -> Result<()> {
        if self.is_cancelled() {
            return Err(SqlctxError::Database("Arrow stream cancelled".into()));
        }
        Ok(())
    }
}

/// Count actual UTF-8 output without allocating a second copy of the payload.
struct JsonBudget {
    remaining: usize,
    limit: usize,
}

impl JsonBudget {
    fn new(limit: usize) -> Self {
        Self {
            remaining: limit,
            limit,
        }
    }

    fn exceeded(&self) -> SqlctxError {
        SqlctxError::InvalidConfig(format!(
            "query result exceeded maximum response size ({} bytes)",
            self.limit
        ))
    }

    fn charge(&mut self, bytes: usize) -> Result<()> {
        self.remaining = self
            .remaining
            .checked_sub(bytes)
            .ok_or_else(|| self.exceeded())?;
        Ok(())
    }

    fn measure(&mut self, value: &impl serde::Serialize) -> Result<()> {
        serde_json::to_writer(&mut *self, value).map_err(|err| {
            if err.is_io() {
                self.exceeded()
            } else {
                adbc_error("failed serializing query result", err)
            }
        })
    }
}

impl Write for JsonBudget {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.remaining = self
            .remaining
            .checked_sub(bytes.len())
            .ok_or_else(|| std::io::Error::other("JSON byte limit reached"))?;
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

impl AdbcExecutionResult {
    /// Check the final transport envelope, including SQL, metadata and escaping.
    pub fn check_json_size(response: &impl serde::Serialize, max_bytes: usize) -> Result<()> {
        JsonBudget::new(max_bytes).measure(response)
    }
}

impl AdbcExecutionRequest {
    /// Execute this request while enforcing optional row and byte caps.
    pub fn execute_bounded(
        self,
        max_rows: Option<usize>,
        max_bytes: Option<usize>,
    ) -> Result<AdbcExecutionResult> {
        execute_with_adbc_limits(self, max_rows, max_bytes)
    }

    /// Execute this request and stream Arrow IPC chunks via callbacks.
    /// `on_ready` is invoked only after `statement.execute()` succeeds and the
    /// Arrow schema is known, so HTTP callers can commit `200 OK` safely.
    pub fn stream_arrow_ipc<R, W>(
        self,
        max_rows: Option<usize>,
        max_bytes: Option<usize>,
        on_ready: R,
        on_chunk: W,
    ) -> Result<usize>
    where
        R: FnOnce(),
        W: FnMut(Vec<u8>) -> std::result::Result<(), ()>,
    {
        self.stream_arrow_ipc_cancellable(
            max_rows,
            max_bytes,
            on_ready,
            on_chunk,
            &AdbcCancellation::default(),
        )
    }

    /// Stream IPC with best-effort driver cancellation during batch reads.
    pub fn stream_arrow_ipc_cancellable<R, W>(
        self,
        max_rows: Option<usize>,
        max_bytes: Option<usize>,
        on_ready: R,
        mut on_chunk: W,
        cancellation: &AdbcCancellation,
    ) -> Result<usize>
    where
        R: FnOnce(),
        W: FnMut(Vec<u8>) -> std::result::Result<(), ()>,
    {
        cancellation.check()?;
        let AdbcExecutionRequest {
            driver,
            sql,
            uri,
            entrypoint,
            database_options,
            connection_options,
        } = self;

        let database_options =
            database_options_with_uri(&driver, entrypoint.as_deref(), uri, database_options);
        let mut managed_driver = load_managed_driver(
            &driver,
            entrypoint.as_deref(),
            AdbcVersion::V110,
            LOAD_FLAG_DEFAULT,
            None,
        )
        .map_err(|e| adbc_error("failed to load ADBC driver", e))?;

        let database = if database_options.is_empty() {
            managed_driver.new_database()
        } else {
            managed_driver.new_database_with_opts(database_options)
        }
        .map_err(|e| adbc_error("failed to create ADBC database", e))?;

        let mut connection = if connection_options.is_empty() {
            database.new_connection()
        } else {
            database.new_connection_with_opts(connection_options)
        }
        .map_err(|e| adbc_error("failed to create ADBC connection", e))?;

        let mut statement = connection
            .new_statement()
            .map_err(|e| adbc_error("failed to create ADBC statement", e))?;
        statement
            .set_sql_query(&sql)
            .map_err(|e| adbc_error("failed to set SQL query", e))?;
        // Each request owns its connection. The driver's statement mutex is
        // held through execute(), so cancellation must use the independent
        // connection handle, which also remains valid during batch reads.
        let cancel_target = Arc::new(connection);
        cancellation
            .state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .connection = Arc::downgrade(&cancel_target);
        cancellation.check()?;
        let mut reader = statement
            .execute()
            .map_err(|e| adbc_error("failed to execute SQL query", e))?;

        cancellation.check()?;
        let schema = reader.schema();
        struct CallbackWriter<F> {
            buf: Vec<u8>,
            total_bytes: usize,
            max_bytes: Option<usize>,
            on_chunk: F,
            disconnected: bool,
        }
        impl<F: FnMut(Vec<u8>) -> std::result::Result<(), ()>> Write for CallbackWriter<F> {
            fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
                if self.disconnected {
                    return Err(std::io::Error::new(
                        std::io::ErrorKind::BrokenPipe,
                        "client disconnected",
                    ));
                }
                self.total_bytes = self.total_bytes.saturating_add(data.len());
                if let Some(limit) = self.max_bytes {
                    if self.total_bytes > limit {
                        return Err(std::io::Error::other(format!(
                            "Arrow IPC response exceeded maximum byte limit ({limit} bytes)"
                        )));
                    }
                }
                self.buf.extend_from_slice(data);
                Ok(data.len())
            }
            fn flush(&mut self) -> std::io::Result<()> {
                if !self.buf.is_empty() {
                    let chunk = std::mem::take(&mut self.buf);
                    if (self.on_chunk)(chunk).is_err() {
                        self.disconnected = true;
                        return Err(std::io::Error::new(
                            std::io::ErrorKind::BrokenPipe,
                            "client disconnected",
                        ));
                    }
                }
                Ok(())
            }
        }

        // Notify caller that query execution succeeded and Arrow schema is ready.
        on_ready();

        let cb_writer = CallbackWriter {
            buf: Vec::new(),
            total_bytes: 0,
            max_bytes,
            on_chunk: &mut on_chunk,
            disconnected: false,
        };
        let mut writer = StreamWriter::try_new(cb_writer, &schema)
            .map_err(|e| adbc_error("failed to create Arrow IPC writer", e))?;
        writer
            .get_mut()
            .flush()
            .map_err(|e| adbc_error("failed sending Arrow schema", e))?;

        let mut row_count = 0usize;
        loop {
            cancellation.check()?;
            let Some(batch) = reader.next() else { break };
            let batch = batch.map_err(|e| adbc_error("failed reading Arrow batch", e))?;
            row_count = row_count.saturating_add(batch.num_rows());
            if let Some(limit) = max_rows {
                if row_count > limit {
                    return Err(SqlctxError::InvalidConfig(format!(
                        "query result exceeded maximum row limit ({limit} rows)"
                    )));
                }
            }
            writer
                .write(&batch)
                .map_err(|e| adbc_error("failed writing Arrow IPC batch", e))?;
            writer
                .get_mut()
                .flush()
                .map_err(|e| adbc_error("failed sending Arrow batch", e))?;
        }
        writer
            .finish()
            .map_err(|e| adbc_error("failed finishing Arrow IPC stream", e))?;
        let mut inner = writer
            .into_inner()
            .map_err(|e| adbc_error("failed finishing Arrow IPC stream", e))?;
        inner
            .flush()
            .map_err(|e| adbc_error("failed sending Arrow end marker", e))?;
        Ok(row_count)
    }
}

pub fn execute_with_adbc(request: AdbcExecutionRequest) -> Result<AdbcExecutionResult> {
    execute_with_adbc_limits(request, None, None)
}

fn execute_with_adbc_limits(
    request: AdbcExecutionRequest,
    max_rows: Option<usize>,
    max_bytes: Option<usize>,
) -> Result<AdbcExecutionResult> {
    let AdbcExecutionRequest {
        driver,
        sql,
        uri,
        entrypoint,
        database_options,
        connection_options,
    } = request;

    let database_options =
        database_options_with_uri(&driver, entrypoint.as_deref(), uri, database_options);
    let mut managed_driver = load_managed_driver(
        &driver,
        entrypoint.as_deref(),
        AdbcVersion::V110,
        LOAD_FLAG_DEFAULT,
        None,
    )
    .map_err(|e| adbc_error("failed to load ADBC driver", e))?;

    let database = if database_options.is_empty() {
        managed_driver.new_database()
    } else {
        managed_driver.new_database_with_opts(database_options)
    }
    .map_err(|e| adbc_error("failed to create ADBC database", e))?;

    let mut connection = if connection_options.is_empty() {
        database.new_connection()
    } else {
        database.new_connection_with_opts(connection_options)
    }
    .map_err(|e| adbc_error("failed to create ADBC connection", e))?;

    let mut statement = connection
        .new_statement()
        .map_err(|e| adbc_error("failed to create ADBC statement", e))?;
    statement
        .set_sql_query(&sql)
        .map_err(|e| adbc_error("failed to set SQL query", e))?;
    let mut reader = statement
        .execute()
        .map_err(|e| adbc_error("failed to execute SQL query", e))?;

    let fields = reader.schema().fields().clone();
    let columns = fields
        .iter()
        .map(|field| field.name().to_string())
        .collect();

    let mut rows: Vec<Vec<AdbcValue>> = Vec::new();
    // Charge rows while consuming batches, before the server clones column
    // names or expands binary cells into arrays of JSON numbers.
    let mut budget = max_bytes.map(JsonBudget::new);
    let mut row_overhead = 2usize; // braces
    if let Some(budget) = &mut budget {
        // An empty result serializes no column names. Measure the per-row
        // overhead independently and only charge it for materialized rows.
        let mut names = JsonBudget::new(usize::MAX);
        for (index, field) in fields.iter().enumerate() {
            names.measure(field.name())?;
            names.charge(1 + usize::from(index != 0))?; // colon and comma
        }
        row_overhead = row_overhead.saturating_add(names.limit - names.remaining);
        budget.charge(2)?; // array brackets
    }
    for batch in &mut reader {
        let batch = batch.map_err(|e| adbc_error("failed reading Arrow batch", e))?;
        if batch.num_columns() > fields.len() {
            return Err(adbc_error(
                "Arrow batch column count exceeds schema field count",
                format!("{} > {}", batch.num_columns(), fields.len()),
            ));
        }
        for row_index in 0..batch.num_rows() {
            if let Some(limit) = max_rows {
                if rows.len() >= limit {
                    return Err(SqlctxError::InvalidConfig(format!(
                        "query result exceeded maximum row limit ({limit} rows)"
                    )));
                }
            }
            if let Some(budget) = &mut budget {
                budget.charge(row_overhead.saturating_add(usize::from(!rows.is_empty())))?;
            }
            let mut values: Vec<AdbcValue> = Vec::with_capacity(batch.num_columns());
            for col_index in 0..batch.num_columns() {
                let field = fields.get(col_index).ok_or_else(|| {
                    adbc_error("Arrow batch column index out of schema bounds", col_index)
                })?;
                let array = batch.column(col_index);
                let cell = array_cell_to_value(array.as_ref(), field.data_type(), row_index)?;
                if let Some(budget) = &mut budget {
                    budget.measure(&cell)?;
                }
                values.push(cell);
            }
            rows.push(values);
        }
    }

    Ok(AdbcExecutionResult { columns, rows })
}

pub fn execute_with_adbc_arrow_ipc(request: AdbcExecutionRequest) -> Result<AdbcArrowIpcResult> {
    let mut bytes = Vec::new();
    let row_count = write_adbc_arrow_ipc(request, &mut bytes)?;
    Ok(AdbcArrowIpcResult { bytes, row_count })
}

pub fn write_adbc_arrow_ipc<W: Write>(request: AdbcExecutionRequest, writer: W) -> Result<usize> {
    let AdbcExecutionRequest {
        driver,
        sql,
        uri,
        entrypoint,
        database_options,
        connection_options,
    } = request;

    let database_options =
        database_options_with_uri(&driver, entrypoint.as_deref(), uri, database_options);
    let mut managed_driver = load_managed_driver(
        &driver,
        entrypoint.as_deref(),
        AdbcVersion::V110,
        LOAD_FLAG_DEFAULT,
        None,
    )
    .map_err(|e| adbc_error("failed to load ADBC driver", e))?;

    let database = if database_options.is_empty() {
        managed_driver.new_database()
    } else {
        managed_driver.new_database_with_opts(database_options)
    }
    .map_err(|e| adbc_error("failed to create ADBC database", e))?;

    let mut connection = if connection_options.is_empty() {
        database.new_connection()
    } else {
        database.new_connection_with_opts(connection_options)
    }
    .map_err(|e| adbc_error("failed to create ADBC connection", e))?;

    let mut statement = connection
        .new_statement()
        .map_err(|e| adbc_error("failed to create ADBC statement", e))?;
    statement
        .set_sql_query(&sql)
        .map_err(|e| adbc_error("failed to set SQL query", e))?;
    let mut reader = statement
        .execute()
        .map_err(|e| adbc_error("failed to execute SQL query", e))?;

    let schema = reader.schema();
    let mut writer = StreamWriter::try_new(writer, &schema)
        .map_err(|e| adbc_error("failed to create Arrow IPC writer", e))?;
    let mut row_count = 0;

    for batch in &mut reader {
        let batch = batch.map_err(|e| adbc_error("failed reading Arrow batch", e))?;
        row_count += batch.num_rows();
        writer
            .write(&batch)
            .map_err(|e| adbc_error("failed writing Arrow IPC batch", e))?;
    }
    writer
        .finish()
        .map_err(|e| adbc_error("failed finishing Arrow IPC stream", e))?;
    let _ = writer
        .into_inner()
        .map_err(|e| adbc_error("failed finishing Arrow IPC stream", e))?;

    Ok(row_count)
}

fn format_decimal_digits(negative: bool, digits: String, scale: i8) -> String {
    if scale <= 0 && digits == "0" {
        return "0".to_string();
    }
    if scale <= 0 {
        let zeros = (-(scale as i32)) as usize;
        let sign = if negative { "-" } else { "" };
        return format!("{sign}{digits}{}", "0".repeat(zeros));
    }

    let scale_usize = scale as usize;
    let rendered = if digits.len() <= scale_usize {
        format!("0.{}{}", "0".repeat(scale_usize - digits.len()), digits)
    } else {
        let split = digits.len() - scale_usize;
        format!("{}.{}", &digits[..split], &digits[split..])
    };

    if negative {
        format!("-{rendered}")
    } else {
        rendered
    }
}

fn decimal128_to_string(value: i128, scale: i8) -> String {
    format_decimal_digits(value < 0, value.unsigned_abs().to_string(), scale)
}

fn decimal256_to_string(value: impl std::fmt::Display, scale: i8) -> String {
    let raw = value.to_string();
    if let Some(digits) = raw.strip_prefix('-') {
        format_decimal_digits(true, digits.to_string(), scale)
    } else {
        format_decimal_digits(false, raw, scale)
    }
}

fn format_date32(days: i32) -> AdbcValue {
    const UNIX_EPOCH_CE_DAYS: i64 = 719_163;
    let ce_days = UNIX_EPOCH_CE_DAYS.saturating_add(i64::from(days));
    if let Ok(ce_i32) = i32::try_from(ce_days) {
        if let Some(date) = NaiveDate::from_num_days_from_ce_opt(ce_i32) {
            return AdbcValue::String(date.format("%Y-%m-%d").to_string());
        }
    }
    AdbcValue::I64(i64::from(days))
}

fn format_date64(ms: i64) -> AdbcValue {
    if let Some(dt) = DateTime::from_timestamp_millis(ms) {
        return AdbcValue::String(dt.format("%Y-%m-%d").to_string());
    }
    AdbcValue::I64(ms)
}

fn format_timestamp(value: i64, unit: &TimeUnit, has_tz: bool) -> AdbcValue {
    let dt = match unit {
        TimeUnit::Second => DateTime::from_timestamp(value, 0),
        TimeUnit::Millisecond => DateTime::from_timestamp_millis(value),
        TimeUnit::Microsecond => DateTime::from_timestamp_micros(value),
        TimeUnit::Nanosecond => Some(DateTime::from_timestamp_nanos(value)),
    };
    if let Some(dt) = dt {
        let formatted = if has_tz {
            dt.to_rfc3339()
        } else {
            dt.naive_utc().format("%Y-%m-%dT%H:%M:%S%.f").to_string()
        };
        return AdbcValue::String(formatted);
    }
    AdbcValue::I64(value)
}

fn format_time(secs: u32, nanos: u32, fallback: i64) -> AdbcValue {
    if let Some(t) = NaiveTime::from_num_seconds_from_midnight_opt(secs, nanos) {
        return AdbcValue::String(t.format("%H:%M:%S%.f").to_string());
    }
    AdbcValue::I64(fallback)
}

fn downcast_error(ty: &str) -> SqlctxError {
    SqlctxError::InvalidConfig(format!("failed to read {ty} column"))
}

fn array_cell_to_value(
    array: &dyn Array,
    data_type: &DataType,
    row_index: usize,
) -> Result<AdbcValue> {
    if array.is_null(row_index) {
        return Ok(AdbcValue::Null);
    }

    match data_type {
        DataType::Null => Ok(AdbcValue::Null),
        DataType::Boolean => Ok(AdbcValue::Bool(
            array
                .as_any()
                .downcast_ref::<BooleanArray>()
                .ok_or_else(|| downcast_error("Boolean"))?
                .value(row_index),
        )),
        DataType::Int8 => Ok(AdbcValue::I64(
            array
                .as_any()
                .downcast_ref::<Int8Array>()
                .ok_or_else(|| downcast_error("Int8"))?
                .value(row_index) as i64,
        )),
        DataType::Int16 => Ok(AdbcValue::I64(
            array
                .as_any()
                .downcast_ref::<Int16Array>()
                .ok_or_else(|| downcast_error("Int16"))?
                .value(row_index) as i64,
        )),
        DataType::Int32 => Ok(AdbcValue::I64(
            array
                .as_any()
                .downcast_ref::<Int32Array>()
                .ok_or_else(|| downcast_error("Int32"))?
                .value(row_index) as i64,
        )),
        DataType::Int64 => Ok(AdbcValue::I64(
            array
                .as_any()
                .downcast_ref::<Int64Array>()
                .ok_or_else(|| downcast_error("Int64"))?
                .value(row_index),
        )),
        DataType::UInt8 => Ok(AdbcValue::U64(
            array
                .as_any()
                .downcast_ref::<UInt8Array>()
                .ok_or_else(|| downcast_error("UInt8"))?
                .value(row_index) as u64,
        )),
        DataType::UInt16 => Ok(AdbcValue::U64(
            array
                .as_any()
                .downcast_ref::<UInt16Array>()
                .ok_or_else(|| downcast_error("UInt16"))?
                .value(row_index) as u64,
        )),
        DataType::UInt32 => Ok(AdbcValue::U64(
            array
                .as_any()
                .downcast_ref::<UInt32Array>()
                .ok_or_else(|| downcast_error("UInt32"))?
                .value(row_index) as u64,
        )),
        DataType::UInt64 => Ok(AdbcValue::U64(
            array
                .as_any()
                .downcast_ref::<UInt64Array>()
                .ok_or_else(|| downcast_error("UInt64"))?
                .value(row_index),
        )),
        DataType::Float16 => Ok(AdbcValue::F64(
            array
                .as_any()
                .downcast_ref::<Float16Array>()
                .ok_or_else(|| downcast_error("Float16"))?
                .value(row_index)
                .to_f32() as f64,
        )),
        DataType::Float32 => Ok(AdbcValue::F64(
            array
                .as_any()
                .downcast_ref::<Float32Array>()
                .ok_or_else(|| downcast_error("Float32"))?
                .value(row_index) as f64,
        )),
        DataType::Float64 => Ok(AdbcValue::F64(
            array
                .as_any()
                .downcast_ref::<Float64Array>()
                .ok_or_else(|| downcast_error("Float64"))?
                .value(row_index),
        )),
        DataType::Utf8 => Ok(AdbcValue::String(
            array
                .as_any()
                .downcast_ref::<StringArray>()
                .ok_or_else(|| downcast_error("Utf8"))?
                .value(row_index)
                .to_string(),
        )),
        DataType::LargeUtf8 => Ok(AdbcValue::String(
            array
                .as_any()
                .downcast_ref::<LargeStringArray>()
                .ok_or_else(|| downcast_error("LargeUtf8"))?
                .value(row_index)
                .to_string(),
        )),
        DataType::Utf8View => Ok(AdbcValue::String(
            array
                .as_any()
                .downcast_ref::<StringViewArray>()
                .ok_or_else(|| downcast_error("Utf8View"))?
                .value(row_index)
                .to_string(),
        )),
        DataType::Binary => Ok(AdbcValue::Bytes(
            array
                .as_any()
                .downcast_ref::<BinaryArray>()
                .ok_or_else(|| downcast_error("Binary"))?
                .value(row_index)
                .to_vec(),
        )),
        DataType::LargeBinary => Ok(AdbcValue::Bytes(
            array
                .as_any()
                .downcast_ref::<LargeBinaryArray>()
                .ok_or_else(|| downcast_error("LargeBinary"))?
                .value(row_index)
                .to_vec(),
        )),
        DataType::BinaryView => Ok(AdbcValue::Bytes(
            array
                .as_any()
                .downcast_ref::<BinaryViewArray>()
                .ok_or_else(|| downcast_error("BinaryView"))?
                .value(row_index)
                .to_vec(),
        )),
        DataType::FixedSizeBinary(_) => Ok(AdbcValue::Bytes(
            array
                .as_any()
                .downcast_ref::<FixedSizeBinaryArray>()
                .ok_or_else(|| downcast_error("FixedSizeBinary"))?
                .value(row_index)
                .to_vec(),
        )),
        DataType::Decimal128(_, scale) => {
            let value = array
                .as_any()
                .downcast_ref::<Decimal128Array>()
                .ok_or_else(|| downcast_error("Decimal128"))?
                .value(row_index);
            Ok(AdbcValue::String(decimal128_to_string(value, *scale)))
        }
        DataType::Decimal256(_, scale) => {
            let value = array
                .as_any()
                .downcast_ref::<Decimal256Array>()
                .ok_or_else(|| downcast_error("Decimal256"))?
                .value(row_index);
            Ok(AdbcValue::String(decimal256_to_string(value, *scale)))
        }
        DataType::Date32 => {
            let days = array
                .as_any()
                .downcast_ref::<Date32Array>()
                .ok_or_else(|| downcast_error("Date32"))?
                .value(row_index);
            Ok(format_date32(days))
        }
        DataType::Date64 => {
            let ms = array
                .as_any()
                .downcast_ref::<Date64Array>()
                .ok_or_else(|| downcast_error("Date64"))?
                .value(row_index);
            Ok(format_date64(ms))
        }
        DataType::Timestamp(unit, tz) => {
            let value = match unit {
                TimeUnit::Second => array
                    .as_any()
                    .downcast_ref::<TimestampSecondArray>()
                    .ok_or_else(|| downcast_error("Timestamp(second)"))?
                    .value(row_index),
                TimeUnit::Millisecond => array
                    .as_any()
                    .downcast_ref::<TimestampMillisecondArray>()
                    .ok_or_else(|| downcast_error("Timestamp(millisecond)"))?
                    .value(row_index),
                TimeUnit::Microsecond => array
                    .as_any()
                    .downcast_ref::<TimestampMicrosecondArray>()
                    .ok_or_else(|| downcast_error("Timestamp(microsecond)"))?
                    .value(row_index),
                TimeUnit::Nanosecond => array
                    .as_any()
                    .downcast_ref::<TimestampNanosecondArray>()
                    .ok_or_else(|| downcast_error("Timestamp(nanosecond)"))?
                    .value(row_index),
            };
            Ok(format_timestamp(value, unit, tz.is_some()))
        }
        DataType::Time32(unit) => match unit {
            TimeUnit::Second => {
                let raw = array
                    .as_any()
                    .downcast_ref::<Time32SecondArray>()
                    .ok_or_else(|| downcast_error("Time32(second)"))?
                    .value(row_index);
                Ok(if raw >= 0 {
                    format_time(raw as u32, 0, i64::from(raw))
                } else {
                    AdbcValue::I64(i64::from(raw))
                })
            }
            TimeUnit::Millisecond => {
                let raw = array
                    .as_any()
                    .downcast_ref::<Time32MillisecondArray>()
                    .ok_or_else(|| downcast_error("Time32(millisecond)"))?
                    .value(row_index);
                Ok(if raw >= 0 {
                    let secs = (raw / 1_000) as u32;
                    let nanos = ((raw % 1_000) * 1_000_000) as u32;
                    format_time(secs, nanos, i64::from(raw))
                } else {
                    AdbcValue::I64(i64::from(raw))
                })
            }
            _ => Err(SqlctxError::InvalidConfig(
                "unsupported Time32 unit in Rust ADBC executor".to_string(),
            )),
        },
        DataType::Time64(unit) => match unit {
            TimeUnit::Microsecond => {
                let raw = array
                    .as_any()
                    .downcast_ref::<Time64MicrosecondArray>()
                    .ok_or_else(|| downcast_error("Time64(microsecond)"))?
                    .value(row_index);
                Ok(if raw >= 0 {
                    let secs = (raw / 1_000_000) as u32;
                    let nanos = ((raw % 1_000_000) * 1_000) as u32;
                    format_time(secs, nanos, raw)
                } else {
                    AdbcValue::I64(raw)
                })
            }
            TimeUnit::Nanosecond => {
                let raw = array
                    .as_any()
                    .downcast_ref::<Time64NanosecondArray>()
                    .ok_or_else(|| downcast_error("Time64(nanosecond)"))?
                    .value(row_index);
                Ok(if raw >= 0 {
                    let secs = (raw / 1_000_000_000) as u32;
                    let nanos = (raw % 1_000_000_000) as u32;
                    format_time(secs, nanos, raw)
                } else {
                    AdbcValue::I64(raw)
                })
            }
            _ => Err(SqlctxError::InvalidConfig(
                "unsupported Time64 unit in Rust ADBC executor".to_string(),
            )),
        },
        DataType::List(_)
        | DataType::LargeList(_)
        | DataType::FixedSizeList(_, _)
        | DataType::Struct(_) => Ok(AdbcValue::String(
            array_cell_to_json(array, row_index)?.to_string(),
        )),
        _ => Err(SqlctxError::InvalidConfig(format!(
            "unsupported Arrow datatype in Rust ADBC executor: {data_type:?}"
        ))),
    }
}

// Only the outer collection is encoded as a string in the flat ADBC API.
// Keep nested collections typed until that last serialization.
fn array_cell_to_json(array: &dyn Array, row: usize) -> Result<serde_json::Value> {
    if array.is_null(row) {
        return Ok(serde_json::Value::Null);
    }
    let child = match array.data_type() {
        DataType::List(_) => array
            .as_any()
            .downcast_ref::<arrow_array::ListArray>()
            .ok_or_else(|| downcast_error("List"))?
            .value(row),
        DataType::LargeList(_) => array
            .as_any()
            .downcast_ref::<arrow_array::LargeListArray>()
            .ok_or_else(|| downcast_error("LargeList"))?
            .value(row),
        DataType::FixedSizeList(_, _) => array
            .as_any()
            .downcast_ref::<arrow_array::FixedSizeListArray>()
            .ok_or_else(|| downcast_error("FixedSizeList"))?
            .value(row),
        DataType::Struct(fields) => {
            let structure = array
                .as_any()
                .downcast_ref::<arrow_array::StructArray>()
                .ok_or_else(|| downcast_error("Struct"))?;
            let mut object = serde_json::Map::with_capacity(fields.len());
            for (field, column) in fields.iter().zip(structure.columns()) {
                object.insert(
                    field.name().clone(),
                    array_cell_to_json(column.as_ref(), row)?,
                );
            }
            return Ok(serde_json::Value::Object(object));
        }
        ty => return Ok(adbc_value_to_json(array_cell_to_value(array, ty, row)?)),
    };
    let items = (0..child.len())
        .map(|i| array_cell_to_json(child.as_ref(), i))
        .collect::<Result<Vec<_>>>()?;
    Ok(serde_json::Value::Array(items))
}

fn adbc_value_to_json(value: AdbcValue) -> serde_json::Value {
    match value {
        AdbcValue::Null => serde_json::Value::Null,
        AdbcValue::Bool(b) => serde_json::Value::Bool(b),
        AdbcValue::I64(v) => serde_json::Value::Number(v.into()),
        AdbcValue::U64(v) => serde_json::Value::Number(v.into()),
        AdbcValue::F64(v) => serde_json::Number::from_f64(v)
            .map(serde_json::Value::Number)
            .unwrap_or(serde_json::Value::Null),
        AdbcValue::String(s) => serde_json::Value::String(s),
        AdbcValue::Bytes(bytes) => {
            let hex: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
            serde_json::Value::String(format!("0x{hex}"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use arrow_schema::{DataType, Field};

    fn assert_single_string_database_option(
        options: &[(OptionDatabase, OptionValue)],
        key: &str,
        expected_value: &str,
    ) {
        assert_eq!(options.len(), 1);
        assert_eq!(options[0].0.as_ref(), key);
        let OptionValue::String(actual_value) = &options[0].1 else {
            panic!("expected string option value, got {:?}", options[0].1);
        };
        assert_eq!(actual_value, expected_value);
    }

    #[test]
    fn test_duckdb_uri_maps_to_path_database_option() {
        let options = database_options_with_uri(
            "/tmp/libduckdb.so",
            Some("duckdb_adbc_init"),
            Some("/tmp/warehouse.duckdb".to_string()),
            Vec::new(),
        );

        assert_single_string_database_option(&options, "path", "/tmp/warehouse.duckdb");
    }

    #[test]
    fn test_duckdb_uri_preserves_explicit_path_option() {
        let options = database_options_with_uri(
            "adbc_driver_duckdb",
            None,
            Some("/tmp/ignored.duckdb".to_string()),
            vec![(
                OptionDatabase::Other("path".to_string()),
                OptionValue::String("/tmp/explicit.duckdb".to_string()),
            )],
        );

        assert_single_string_database_option(&options, "path", "/tmp/explicit.duckdb");
    }

    #[test]
    fn test_driver_name_candidates_tries_both_naming_schemes() {
        // Short name (dbc manifest convention) also tries the canonical prefix.
        assert_eq!(
            driver_name_candidates("duckdb"),
            vec!["duckdb".to_string(), "adbc_driver_duckdb".to_string()]
        );
        // Canonical prefix also tries the short manifest name.
        assert_eq!(
            driver_name_candidates("adbc_driver_duckdb"),
            vec!["adbc_driver_duckdb".to_string(), "duckdb".to_string()]
        );
        // Explicit library paths are passed through untouched.
        assert_eq!(
            driver_name_candidates("/tmp/libduckdb.dylib"),
            vec!["/tmp/libduckdb.dylib".to_string()]
        );
        assert_eq!(
            driver_name_candidates(".\\drivers\\duckdb.dll"),
            vec![".\\drivers\\duckdb.dll".to_string()]
        );
    }

    #[test]
    fn test_non_duckdb_uri_uses_canonical_uri_option() {
        let options = database_options_with_uri(
            "adbc_driver_sqlite",
            None,
            Some(":memory:".to_string()),
            Vec::new(),
        );

        assert_single_string_database_option(&options, OptionDatabase::Uri.as_ref(), ":memory:");
    }

    #[test]
    fn test_decimal128_to_string() {
        assert_eq!(decimal128_to_string(12345, 2), "123.45");
        assert_eq!(decimal128_to_string(-12345, 2), "-123.45");
        assert_eq!(decimal128_to_string(15, 4), "0.0015");
        // Edge cases that previously panicked with integer overflow:
        assert_eq!(
            decimal128_to_string(i128::MIN, 2),
            "-1701411834604692317316873037158841057.28"
        );
        assert_eq!(
            decimal128_to_string(1, i8::MIN),
            format!("1{}", "0".repeat(128))
        );
        assert_eq!(
            decimal128_to_string(i128::MAX, -40),
            format!("{}{}", i128::MAX, "0".repeat(40))
        );
        assert_eq!(decimal128_to_string(0, -10), "0");
        assert_eq!(decimal128_to_string(0, 2), "0.00");
        assert_eq!(decimal256_to_string(0, 2), "0.00");
        assert_eq!(decimal256_to_string(0, -10), "0");
    }

    #[test]
    fn test_array_cell_to_value_int32_and_null() {
        let array = Int32Array::from(vec![Some(7), None]);
        assert_eq!(
            array_cell_to_value(&array, &DataType::Int32, 0).unwrap(),
            AdbcValue::I64(7)
        );
        assert_eq!(
            array_cell_to_value(&array, &DataType::Int32, 1).unwrap(),
            AdbcValue::Null
        );
    }

    #[test]
    fn test_array_cell_to_value_binary() {
        let array = BinaryArray::from(vec![Some(b"abc".as_slice())]);
        assert_eq!(
            array_cell_to_value(&array, &DataType::Binary, 0).unwrap(),
            AdbcValue::Bytes(b"abc".to_vec())
        );
    }

    #[test]
    fn test_array_cell_to_value_temporal_views_and_nested() {
        let date = Date32Array::from(vec![Some(19723)]); // 2024-01-01
        assert_eq!(
            array_cell_to_value(&date, &DataType::Date32, 0).unwrap(),
            AdbcValue::String("2024-01-01".to_string())
        );

        let ts = TimestampMicrosecondArray::from(vec![Some(1_704_067_200_000_000)]);
        assert_eq!(
            array_cell_to_value(&ts, &DataType::Timestamp(TimeUnit::Microsecond, None), 0).unwrap(),
            AdbcValue::String("2024-01-01T00:00:00".to_string())
        );

        let view = StringViewArray::from(vec![Some("hello")]);
        assert_eq!(
            array_cell_to_value(&view, &DataType::Utf8View, 0).unwrap(),
            AdbcValue::String("hello".to_string())
        );

        let mut list_builder =
            arrow_array::builder::ListBuilder::new(arrow_array::builder::Int32Builder::new());
        list_builder.values().append_value(1);
        list_builder.values().append_value(2);
        list_builder.append(true);
        let list_array = list_builder.finish();
        let list_dt = list_array.data_type().clone();
        assert_eq!(
            array_cell_to_value(&list_array, &list_dt, 0).unwrap(),
            AdbcValue::String("[1,2]".to_string())
        );

        let struct_array = arrow_array::StructArray::from(vec![(
            Arc::new(Field::new("k", DataType::Utf8, true)),
            Arc::new(StringArray::from(vec![Some("v")])) as Arc<dyn Array>,
        )]);
        let struct_dt = struct_array.data_type().clone();
        assert_eq!(
            array_cell_to_value(&struct_array, &struct_dt, 0).unwrap(),
            AdbcValue::String("{\"k\":\"v\"}".to_string())
        );
    }

    #[test]
    fn nested_arrow_cells_preserve_json_types() {
        use arrow_array::builder::{ListBuilder, StringBuilder, StructBuilder};
        let fields = vec![Field::new("label", DataType::Utf8, true)];
        let mut list = ListBuilder::new(StructBuilder::from_fields(fields, 1));
        list.values()
            .field_builder::<StringBuilder>(0)
            .unwrap()
            .append_value("[text]");
        list.values().append(true);
        list.append(true);
        let list = list.finish();
        let outer = arrow_array::StructArray::from(vec![(
            Arc::new(Field::new("rows", list.data_type().clone(), true)),
            Arc::new(list.clone()) as Arc<dyn Array>,
        )]);
        let decode = |array: &dyn Array| {
            let AdbcValue::String(text) = array_cell_to_value(array, array.data_type(), 0).unwrap()
            else {
                panic!("expected JSON string")
            };
            serde_json::from_str::<serde_json::Value>(&text).unwrap()
        };
        assert_eq!(decode(&list), serde_json::json!([{"label": "[text]"}]));
        assert_eq!(
            decode(&outer),
            serde_json::json!({"rows": [{"label": "[text]"}]})
        );
    }

    #[test]
    fn json_budget_counts_escaped_text_binary_names_and_envelopes() {
        let name = "customer_".repeat(30);
        let row =
            serde_json::json!({(name): AdbcValue::Bytes(vec![255; 1024]), "label": "é\\\"\n"});
        let payload = serde_json::json!({"rows": [row, row], "sql": "select 1", "row_count": 2});
        let encoded = serde_json::to_vec(&payload).unwrap();
        assert!(encoded.len() > 8192);
        assert!(AdbcExecutionResult::check_json_size(&payload, encoded.len()).is_ok());
        assert!(AdbcExecutionResult::check_json_size(&payload, encoded.len() - 1).is_err());
    }

    #[test]
    fn cancelled_arrow_request_stops_before_driver_access() {
        let handle = AdbcCancellation::default();
        handle.clone().cancel();
        let request = AdbcExecutionRequest {
            driver: "duckdb".into(),
            sql: "SELECT 1".into(),
            uri: None,
            entrypoint: None,
            database_options: vec![],
            connection_options: vec![],
        };
        let error = request
            .stream_arrow_ipc_cancellable(
                None,
                None,
                || panic!("cancelled request became ready"),
                |_| Ok(()),
                &handle,
            )
            .unwrap_err();
        assert!(error.to_string().contains("cancelled"));
    }

    #[test]
    fn test_adbc_execution_request_debug_redacts_secrets() {
        let req = AdbcExecutionRequest {
            driver: "postgresql".to_string(),
            sql: "SELECT 1".to_string(),
            uri: Some("postgresql://alice:s3cr3t@db.example.com/prod?token=tok123".to_string()),
            entrypoint: None,
            database_options: vec![(
                OptionDatabase::Other("password".to_string()),
                OptionValue::String("pw_hidden".to_string()),
            )],
            connection_options: vec![(
                OptionConnection::Other("auth_token".to_string()),
                OptionValue::String("bearer_hidden".to_string()),
            )],
        };
        let rendered = format!("{req:?}");
        assert!(!rendered.contains("s3cr3t"), "{rendered}");
        assert!(!rendered.contains("tok123"), "{rendered}");
        assert!(!rendered.contains("pw_hidden"), "{rendered}");
        assert!(!rendered.contains("bearer_hidden"), "{rendered}");
    }
}
