use dax_parser::{
    format_expression_with_options, format_expression_with_style, format_query_with_options,
    format_query_with_style, lex_with_dialect, parse_expression_lossless_with_dialect,
    parse_expression_with_dialect, parse_query_lossless_with_dialect, parse_query_with_dialect,
    recover_expression_with_dialect, recover_query_with_dialect, validate_expression,
    validate_expression_against_model, validate_query, validate_query_against_model, Dialect,
    FormatOptions, FormatStyle, ModelMetadata, ModelTable, Parser, TokenKind, ValidationOptions,
};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn to_json(value: impl serde::Serialize) -> Result<String, String> {
    serde_json::to_string(&value).map_err(|err| err.to_string())
}

fn dialect(
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> Dialect {
    Dialect {
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    }
}

fn format_options(localized: bool) -> FormatOptions {
    if localized {
        FormatOptions::localized()
    } else {
        FormatOptions::canonical()
    }
}

fn model_metadata(input: &str) -> Result<ModelMetadata, String> {
    let raw: serde_json::Value = serde_json::from_str(input).map_err(|err| err.to_string())?;
    let tables = raw
        .get("tables")
        .and_then(serde_json::Value::as_array)
        .ok_or_else(|| "model metadata must contain a tables array".to_string())?;
    let tables = tables
        .iter()
        .map(|table| {
            let name = table
                .get("name")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| "model table name must be a string".to_string())?;
            let string_list = |field: &str| -> Result<Vec<String>, String> {
                table
                    .get(field)
                    .and_then(serde_json::Value::as_array)
                    .ok_or_else(|| format!("model table {field} must be an array"))?
                    .iter()
                    .map(|value| {
                        value
                            .as_str()
                            .map(str::to_owned)
                            .ok_or_else(|| format!("model table {field} values must be strings"))
                    })
                    .collect()
            };
            Ok(ModelTable {
                name: name.to_owned(),
                columns: string_list("columns")?,
                measures: string_list("measures")?,
            })
        })
        .collect::<Result<Vec<_>, String>>()?;
    Ok(ModelMetadata { tables })
}

#[pyfunction(
    name = "parse_expression",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn parse_expression_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let expr = parse_expression_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(expr)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "parse_query",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn parse_query_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let query = parse_query_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(query)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "lex",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn lex_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let tokens = lex_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(tokens)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "validate_expression",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true,
        report_unrecognized_functions=false
    )
)]
#[allow(clippy::too_many_arguments)]
fn validate_expression_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
    report_unrecognized_functions: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let expr = parse_expression_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(validate_expression(
            &expr,
            ValidationOptions {
                report_unrecognized_functions,
            },
        ))
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "validate_query",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true,
        report_unrecognized_functions=false
    )
)]
#[allow(clippy::too_many_arguments)]
fn validate_query_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
    report_unrecognized_functions: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let query = parse_query_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(validate_query(
            &query,
            ValidationOptions {
                report_unrecognized_functions,
            },
        ))
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "format_expression",
    signature = (
        input,
        localized=false,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true,
        sqlbi=false
    )
)]
#[allow(clippy::too_many_arguments)]
fn format_expression_py(
    py: Python<'_>,
    input: &str,
    localized: bool,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
    sqlbi: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    let options = format_options(localized);
    py.detach(|| -> Result<String, String> {
        let tokens = lex_with_dialect(input, d).map_err(|err| err.to_string())?;
        let has_formula_marker = sqlbi
            && tokens
                .iter()
                .find(|token| !matches!(token.kind, TokenKind::DocComment(_)))
                .is_some_and(|token| matches!(token.kind, TokenKind::Eq));
        let mut parser = Parser::new(tokens, d);
        let expr = parser
            .parse_formula_expression()
            .map_err(|err| err.to_string())?;
        let formatted = if sqlbi {
            format_expression_with_style(&expr, options, FormatStyle::Sqlbi)
        } else {
            format_expression_with_options(&expr, options)
        };
        if has_formula_marker {
            Ok(format!("=\n{formatted}"))
        } else {
            Ok(formatted)
        }
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "format_query",
    signature = (
        input,
        localized=false,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true,
        sqlbi=false
    )
)]
#[allow(clippy::too_many_arguments)]
fn format_query_py(
    py: Python<'_>,
    input: &str,
    localized: bool,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
    sqlbi: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    let options = format_options(localized);
    py.detach(|| -> Result<String, String> {
        let query = parse_query_with_dialect(input, d).map_err(|err| err.to_string())?;
        Ok(if sqlbi {
            format_query_with_style(&query, options, FormatStyle::Sqlbi)
        } else {
            format_query_with_options(&query, options)
        })
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "parse_expression_lossless",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn parse_expression_lossless_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let result =
            parse_expression_lossless_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(result)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "parse_query_lossless",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn parse_query_lossless_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let result = parse_query_lossless_with_dialect(input, d).map_err(|err| err.to_string())?;
        to_json(result)
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "recover_expression",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn recover_expression_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| to_json(recover_expression_with_dialect(input, d)))
        .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "recover_query",
    signature = (
        input,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
fn recover_query_py(
    py: Python<'_>,
    input: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| to_json(recover_query_with_dialect(input, d)))
        .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "validate_expression_against_model",
    signature = (
        input,
        model_json,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
#[allow(clippy::too_many_arguments)]
fn validate_expression_against_model_py(
    py: Python<'_>,
    input: &str,
    model_json: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let expr = parse_expression_with_dialect(input, d).map_err(|err| err.to_string())?;
        let model = model_metadata(model_json)?;
        to_json(validate_expression_against_model(&expr, &model))
    })
    .map_err(PyValueError::new_err)
}

#[pyfunction(
    name = "validate_query_against_model",
    signature = (
        input,
        model_json,
        allow_semicolon_separators=true,
        allow_decimal_comma=false,
        allow_dash_dash_comments=true,
        allow_double_slash_comments=true,
        allow_block_comments=true
    )
)]
#[allow(clippy::too_many_arguments)]
fn validate_query_against_model_py(
    py: Python<'_>,
    input: &str,
    model_json: &str,
    allow_semicolon_separators: bool,
    allow_decimal_comma: bool,
    allow_dash_dash_comments: bool,
    allow_double_slash_comments: bool,
    allow_block_comments: bool,
) -> PyResult<String> {
    let d = dialect(
        allow_semicolon_separators,
        allow_decimal_comma,
        allow_dash_dash_comments,
        allow_double_slash_comments,
        allow_block_comments,
    );
    py.detach(|| {
        let query = parse_query_with_dialect(input, d).map_err(|err| err.to_string())?;
        let model = model_metadata(model_json)?;
        to_json(validate_query_against_model(&query, &model))
    })
    .map_err(PyValueError::new_err)
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(parse_expression_py, m)?)?;
    m.add_function(wrap_pyfunction!(parse_query_py, m)?)?;
    m.add_function(wrap_pyfunction!(lex_py, m)?)?;
    m.add_function(wrap_pyfunction!(validate_expression_py, m)?)?;
    m.add_function(wrap_pyfunction!(validate_query_py, m)?)?;
    m.add_function(wrap_pyfunction!(format_expression_py, m)?)?;
    m.add_function(wrap_pyfunction!(format_query_py, m)?)?;
    m.add_function(wrap_pyfunction!(parse_expression_lossless_py, m)?)?;
    m.add_function(wrap_pyfunction!(parse_query_lossless_py, m)?)?;
    m.add_function(wrap_pyfunction!(recover_expression_py, m)?)?;
    m.add_function(wrap_pyfunction!(recover_query_py, m)?)?;
    m.add_function(wrap_pyfunction!(validate_expression_against_model_py, m)?)?;
    m.add_function(wrap_pyfunction!(validate_query_against_model_py, m)?)?;
    Ok(())
}
