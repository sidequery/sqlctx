//! A layer can reuse an immutable native graph while its Python declarations
//! are unchanged. Graph version alone misses edits to nested model fields.

use std::borrow::Cow;

use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTuple};

use super::semantic_input_error;
use crate::semantic_input::{
    compile_prepared, validate_prepared, with_semantic_stack, SemanticInput,
};

type Objects = Vec<Py<PyAny>>;
type Entries = Vec<[Py<PyAny>; 2]>;

// Hold strong references so identity cannot be recycled. Check every edge
// (including dict order), and descend only into containers with known state.
// Arbitrary metadata objects simply disable reuse for this graph.
#[derive(Default)]
struct Declarations {
    roots: Objects,
    dicts: Vec<(Py<PyDict>, Entries)>,
    lists: Vec<(Py<PyList>, Objects)>,
    models: Vec<(Py<PyAny>, Py<PyDict>, Py<PyFrozenSet>)>,
}

impl Declarations {
    fn capture(
        &mut self,
        value: &Bound<'_, PyAny>,
        base: &Bound<'_, PyAny>,
        depth: usize,
    ) -> PyResult<bool> {
        if depth > 64 {
            return Ok(false);
        }
        if value.is_none()
            || value.is_exact_instance_of::<PyString>()
            || value.is_exact_instance_of::<PyBool>()
            || value.is_exact_instance_of::<PyInt>()
            || value.is_exact_instance_of::<PyFloat>()
        {
            return Ok(true);
        }
        if let Ok(dict) = value.cast_exact::<PyDict>() {
            let mut items = Vec::with_capacity(dict.len());
            for (key, item) in dict.iter() {
                if !key.is_exact_instance_of::<PyString>()
                    || !self.capture(&item, base, depth + 1)?
                {
                    return Ok(false);
                }
                items.push([key.unbind(), item.unbind()]);
            }
            self.dicts.push((dict.clone().unbind(), items));
        } else if let Ok(list) = value.cast_exact::<PyList>() {
            let mut items = Vec::with_capacity(list.len());
            for item in list.iter() {
                if !self.capture(&item, base, depth + 1)? {
                    return Ok(false);
                }
                items.push(item.unbind());
            }
            self.lists.push((list.clone().unbind(), items));
        } else if value.is_instance(base)?
            && value
                .get_type()
                .module()?
                .to_str()?
                .starts_with("sqlctx.core.")
        {
            let py = value.py();
            let dict = value.getattr("__dict__")?.cast_into::<PyDict>()?;
            if !Self::plain_model(value)? || !self.capture(&dict, base, depth + 1)? {
                return Ok(false);
            }
            // Inheritance distinguishes a missing field from an explicit default.
            let fields = value
                .getattr("__pydantic_fields_set__")?
                .cast_into::<PySet>()?;
            let fields = PyFrozenSet::new(py, fields.iter())?;
            self.models
                .push((value.clone().unbind(), dict.unbind(), fields.unbind()));
        } else {
            return Ok(false);
        }
        Ok(true)
    }

    fn plain_model(value: &Bound<'_, PyAny>) -> PyResult<bool> {
        let py = value.py();
        Ok(value
            .getattr(pyo3::intern!(py, "__pydantic_private__"))?
            .is_none()
            && value
                .getattr(pyo3::intern!(py, "__pydantic_extra__"))?
                .is_none())
    }

    fn matches(&self, roots: &Bound<'_, PyTuple>) -> PyResult<bool> {
        let py = roots.py();
        if roots.len() != self.roots.len() || !roots.iter().zip(&self.roots).all(|(a, b)| a.is(b)) {
            return Ok(false);
        }
        for (obj, dict, fields) in &self.models {
            let obj = obj.bind(py);
            if !obj.getattr(pyo3::intern!(py, "__dict__"))?.is(dict)
                || !Self::plain_model(obj)?
                || !obj
                    .getattr(pyo3::intern!(py, "__pydantic_fields_set__"))?
                    .eq(fields.bind(py))?
            {
                return Ok(false);
            }
        }
        for (dict, items) in &self.dicts {
            let dict = dict.bind(py);
            if dict.len() != items.len()
                || !dict
                    .iter()
                    .zip(items)
                    .all(|((key, value), [k, v])| key.is(k) && value.is(v))
            {
                return Ok(false);
            }
        }
        Ok(self.lists.iter().all(|(list, items)| {
            let list = list.bind(py);
            list.len() == items.len() && list.iter().zip(items).all(|(a, b)| a.is(b))
        }))
    }
}

#[pyclass(frozen, module = "sqlctx_rs")]
pub(super) struct PreparedInput {
    input: SemanticInput,
    references_only: bool,
    declarations: Option<Declarations>,
}

#[pymethods]
impl PreparedInput {
    fn reference_errors(
        &self,
        metrics: Vec<String>,
        dimensions: Vec<String>,
    ) -> Option<Vec<String>> {
        self.references_only
            .then(|| self.input.reference_errors(&metrics, &dimensions))
    }

    fn matches(&self, roots: &Bound<'_, PyTuple>) -> PyResult<bool> {
        match &self.declarations {
            Some(declarations) => declarations.matches(roots),
            None => Ok(false),
        }
    }
}

impl PreparedInput {
    pub(super) fn compile(&self, py: Python<'_>, query: &str) -> PyResult<String> {
        with_semantic_stack(|| compile_prepared(Cow::Borrowed(&self.input), query, true))
            .map_err(|error| semantic_input_error(py, error))
    }

    pub(super) fn validate(&self, py: Python<'_>, query: &str) -> PyResult<Vec<String>> {
        with_semantic_stack(|| validate_prepared(Cow::Borrowed(&self.input), query))
            .map_err(|error| semantic_input_error(py, error))
    }
}

#[pyfunction]
pub(super) fn prepare_semantic_input(
    py: Python<'_>,
    roots: &Bound<'_, PyTuple>,
    serialize: &Bound<'_, PyAny>,
) -> PyResult<PreparedInput> {
    let base = py.import("pydantic")?.getattr("BaseModel")?;
    let mut state = Declarations::default();
    let mut reusable = true;
    for root in roots.iter() {
        if !state.capture(&root, &base, 0)? {
            reusable = false;
            break;
        }
        state.roots.push(root.unbind());
    }
    let json = serialize.call0()?;
    let json = json.extract::<&str>()?;
    let (input, references_only) = with_semantic_stack(|| {
        let input = SemanticInput::decode_scoped(json, true)?;
        let references_only = input.references_only();
        Ok((input, references_only))
    })
    .map_err(|error| semantic_input_error(py, error))?;
    Ok(PreparedInput {
        input,
        references_only,
        declarations: reusable.then_some(state),
    })
}
