//! Strict Ossie Layer 3 against a named scope in a persisted DuckDB catalog.
use super::*;
use crate::adapters::ossie::{parse_ossie_content, OssieSerialization};
use crate::sql::SqlGenerator;

#[no_mangle]
pub extern "C" fn sqlctx_snapshot_ossie_query(
    snapshot: *const c_char,
    model_name: *const c_char,
    query_json: *const c_char,
) -> SqlctxRewriteResult {
    semantic_result(
        guard(|| {
            let snapshot = optional_arg(snapshot, "snapshot")?;
            let model_name = required_arg(model_name, "model_name")?;
            let query_json = required_arg(query_json, "query_json")?;
            crate::semantic_input::with_semantic_stack(|| {
                let query =
                    parse_ossie_content(&query_json, OssieSerialization::Json).map_err(|err| {
                        crate::error::SqlctxError::Validation(format!("E_INVALID_QUERY: {err}"))
                    })?;
                let graph = Snapshot::parse(&snapshot)
                    .and_then(Snapshot::into_graph)
                    .map_err(crate::error::SqlctxError::Validation)?
                    .ossie_scope(&model_name)?;
                SqlGenerator::new(&graph).generate_ossie_wide(&query)
            })
            .map_err(|err| err.to_string())
        })
        .map_err(semantic_error),
    )
}
