//! View DDL and binding for the Python session catalog. Only physical tables
//! and stored views are qualified; names in a WITH scope stay local.
use super::semantic_input_error;
use crate::error::{Result, SqlctxError};
use crate::semantic_input::{dialects, with_semantic_stack, SemanticInput};
use crate::sql::rewriter::ossie_relational::{key, preprocess_measure_syntax, view_parts};
use crate::sql::{transform_nodes, QueryRewriter};
use polyglot_sql::expressions::{Identifier, TableRef, With};
use polyglot_sql::{DialectType, Expression};
use pyo3::prelude::*;
use serde_json::json;
use std::collections::{HashMap, HashSet};

fn one(sql: &str, dialect: DialectType) -> Result<Expression> {
    let mut all = dialects::parse_many(sql, dialect)?;
    if all.len() != 1 {
        return Err(SqlctxError::Validation(
            "Expected a single view query".into(),
        ));
    }
    Ok(all.remove(0))
}

#[pyfunction]
fn ossie_view_names(py: Python<'_>, sql: &str, dialect: &str) -> PyResult<Vec<Vec<String>>> {
    py.detach(|| {
        with_semantic_stack(|| {
            let dialect = dialects::parse_dialect(dialect)?;
            let Expression::Select(select) = one(&format!("SELECT 1 FROM {sql}"), dialect)? else {
                return Err(SqlctxError::Validation("Expected a view name".into()));
            };
            select
                .from
                .into_iter()
                .flat_map(|from| from.expressions)
                .map(|expr| match expr {
                    Expression::Table(table) => Ok(view_parts(&table, dialect)),
                    _ => Err(SqlctxError::Validation("Expected a view name".into())),
                })
                .collect()
        })
    })
    .map_err(|error| semantic_input_error(py, error))
}

#[pyfunction]
#[pyo3(signature = (sql, dialect, physical=None))]
fn ossie_view_ddl(
    py: Python<'_>,
    sql: &str,
    dialect: &str,
    physical: Option<&str>,
) -> PyResult<Option<String>> {
    py.detach(|| {
        with_semantic_stack(|| {
            let dialect = dialects::parse_dialect(dialect)?;
            let mut statements = dialects::parse_many(&preprocess_measure_syntax(sql)?, dialect)?;
            if statements.len() != 1 {
                return Ok(None);
            }
            let render =
                |expr: &Expression| dialects::generate_preserving_null_order(expr, dialect, dialect);
            match statements.remove(0) {
                Expression::DropView(drop) => {
                    let names: Vec<_> = std::iter::once(&drop.name)
                        .chain(&drop.additional_names)
                        .map(|table| view_parts(table, dialect))
                        .collect();
                    Ok(Some(json!({"drop": names}).to_string()))
                }
                Expression::CreateView(mut view) => {
                    if let Some(physical) = physical {
                        view.query = one(physical, dialect)?;
                        return render(&Expression::CreateView(view)).map(Some);
                    }
                    let mut query = render(&view.query)?;
                    if !view.columns.is_empty() {
                        let aliases = view
                            .columns
                            .iter()
                            .map(|col| render(&Expression::Identifier(col.name.clone())))
                            .collect::<Result<Vec<_>>>()?;
                        query = format!(
                            "SELECT * FROM ({query}) AS __ossie_view_columns({})",
                            aliases.join(", ")
                        );
                    }
                    let ddl = json!({
                        "create": view_parts(&view.name, dialect),
                        "temporary": view.temporary,
                        "exists": view.if_not_exists,
                        "query": query,
                    });
                    Ok(Some(ddl.to_string()))
                }
                _ => Ok(None),
            }
        })
    })
    .map_err(|error| semantic_input_error(py, error))
}

fn scope(node: &mut Expression) -> Option<&mut Option<With>> {
    match node {
        Expression::Select(s) => Some(&mut s.with),
        Expression::Union(s) => Some(&mut s.with),
        Expression::Intersect(s) => Some(&mut s.with),
        Expression::Except(s) => Some(&mut s.with),
        _ => None,
    }
}

fn bind(
    mut node: Expression,
    inherited: &HashSet<String>,
    resolve: &mut impl FnMut(&mut TableRef) -> Result<()>,
) -> Result<Expression> {
    let mut ctes = inherited.clone();
    let mut clause = scope(&mut node).and_then(Option::take);
    if let Some(with) = &mut clause {
        for cte in &mut with.ctes {
            let alias = key(&cte.alias);
            if with.recursive {
                ctes.insert(alias.clone());
            }
            cte.this = bind(
                std::mem::replace(&mut cte.this, Expression::null()),
                &ctes,
                resolve,
            )?;
            ctes.insert(alias);
        }
    }
    node = transform_nodes(node, &mut |child| {
        if let Expression::Table(table) = child {
            if table.catalog.is_none()
                && table.schema.is_none()
                && ctes.contains(&key(&table.name))
            {
                return Ok(None);
            }
            let mut table = table.clone();
            resolve(&mut table)?;
            return Ok(Some(Expression::Table(table)));
        }
        if matches!(child,Expression::Select(s) if s.with.is_some())
            || matches!(child,Expression::Union(s) if s.with.is_some())
            || matches!(child,Expression::Intersect(s) if s.with.is_some())
            || matches!(child,Expression::Except(s) if s.with.is_some())
        {
            return bind(child.clone(), &ctes, resolve).map(Some);
        }
        Ok(None)
    })?;
    if let Some(slot) = scope(&mut node) {
        *slot = clause;
    }
    Ok(node)
}

type Bindings = Vec<(Vec<String>, [String; 3])>;

#[pyfunction]
#[pyo3(signature = (sql, dialect, bindings, graph=None))]
fn ossie_bind_view(
    py: Python<'_>,
    sql: &str,
    dialect: &str,
    bindings: Bindings,
    graph: Option<&str>,
) -> PyResult<String> {
    py.detach(|| {
        with_semantic_stack(|| {
            let dialect = dialects::parse_dialect(dialect)?;
            let bindings: HashMap<_, _> = bindings.into_iter().collect();
            let query = one(sql, dialect)?;
            let input = graph
                .map(|json| SemanticInput::decode_scoped(json, true))
                .transpose()?;
            let planner = input.as_ref().map(|input| QueryRewriter::new(&input.graph));
            let mut sources = Vec::new();
            let query = bind(query, &HashSet::new(), &mut |table| {
                let name = view_parts(table, dialect);
                if let Some([catalog, schema, relation]) = bindings.get(&name) {
                    if planner.is_some() && table.alias.is_none() {
                        table.alias = Some(table.name.clone());
                    }
                    table.catalog =
                        (dialect != DialectType::ClickHouse).then(|| Identifier::quoted(catalog));
                    table.schema = Some(Identifier::quoted(schema));
                    table.name = Identifier::quoted(relation);
                } else {
                    let semantic = if let Some(planner) = &planner {
                        planner.ossie_relational_query_relevant(
                            &Expression::Table(Box::new(table.clone())),
                            dialect,
                        )?
                    } else {
                        false
                    };
                    sources.push((name, semantic));
                }
                Ok(())
            })?;
            let relevant = if let Some(planner) = planner {
                planner.ossie_relational_query_relevant(&query, dialect)?
            } else {
                false
            };
            let rendered = dialects::generate_preserving_null_order(&query, dialect, dialect)?;
            Ok(json!({"sources":sources,"relevant":relevant,"sql":rendered}).to_string())
        })
    })
    .map_err(|error| semantic_input_error(py, error))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ossie_view_names, m)?)?;
    m.add_function(wrap_pyfunction!(ossie_view_ddl, m)?)?;
    m.add_function(wrap_pyfunction!(ossie_bind_view, m)?)?;
    Ok(())
}
