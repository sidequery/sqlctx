#[cfg(feature = "python")]
#[pyo3::pymodule]
fn sqlctx_rs(m: &pyo3::Bound<'_, pyo3::types::PyModule>) -> pyo3::PyResult<()> {
    sqlctx::python::register_module(m)
}
