//! A layer can reuse an immutable native graph while its Python declarations
//! are unchanged. Graph version alone misses edits to nested model fields.

use std::borrow::Cow;
use std::collections::HashSet;
use std::sync::Mutex;

use pyo3::gc::{PyTraverseError, PyVisit};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyFrozenSet, PyInt, PyList, PySet, PyString, PyTuple};

use super::semantic_input_error;
use crate::semantic_input::{
    compile_prepared, validate_prepared, with_semantic_stack, SemanticInput,
};

type Objects = Vec<Py<PyAny>>;
type Entries = Vec<[Py<PyAny>; 2]>;

const MAX_CAPTURE_DEPTH: usize = 64;
const MAX_CAPTURE_NODES: usize = 100_000;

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
        active: &mut HashSet<usize>,
        visited: &mut HashSet<usize>,
    ) -> PyResult<bool> {
        if depth > MAX_CAPTURE_DEPTH {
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
        let ptr_id = value.as_ptr() as usize;
        // Reject reference cycles to avoid infinite recursion / uncollectable snapshots.
        if active.contains(&ptr_id) {
            return Ok(false);
        }
        // Shared DAG nodes already captured and validated need not be re-traversed.
        if visited.contains(&ptr_id) {
            return Ok(true);
        }
        if visited.len() >= MAX_CAPTURE_NODES {
            return Ok(false);
        }
        active.insert(ptr_id);

        let result = (|| -> PyResult<bool> {
            if let Ok(dict) = value.cast_exact::<PyDict>() {
                let mut items = Vec::with_capacity(dict.len());
                for (key, item) in dict.iter() {
                    if !key.is_exact_instance_of::<PyString>()
                        || !self.capture(&item, base, depth + 1, active, visited)?
                    {
                        return Ok(false);
                    }
                    items.push([key.unbind(), item.unbind()]);
                }
                self.dicts.push((dict.clone().unbind(), items));
            } else if let Ok(list) = value.cast_exact::<PyList>() {
                let mut items = Vec::with_capacity(list.len());
                for item in list.iter() {
                    if !self.capture(&item, base, depth + 1, active, visited)? {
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
                if !Self::plain_model(value)?
                    || !self.capture(&dict, base, depth + 1, active, visited)?
                {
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
        })();

        active.remove(&ptr_id);
        if matches!(result, Ok(true)) {
            visited.insert(ptr_id);
        }
        result
    }

    fn traverse(&self, visit: &PyVisit<'_>) -> Result<(), PyTraverseError> {
        for obj in &self.roots {
            visit.call(obj)?;
        }
        for (dict, items) in &self.dicts {
            visit.call(dict)?;
            for [k, v] in items {
                visit.call(k)?;
                visit.call(v)?;
            }
        }
        for (list, items) in &self.lists {
            visit.call(list)?;
            for item in items {
                visit.call(item)?;
            }
        }
        for (obj, dict, fields) in &self.models {
            visit.call(obj)?;
            visit.call(dict)?;
            visit.call(fields)?;
        }
        Ok(())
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
    declarations: Mutex<Option<Declarations>>,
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
        let guard = self
            .declarations
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        match guard.as_ref() {
            Some(declarations) => declarations.matches(roots),
            None => Ok(false),
        }
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        if let Ok(guard) = self.declarations.try_lock() {
            if let Some(declarations) = guard.as_ref() {
                declarations.traverse(&visit)?;
            }
        }
        Ok(())
    }

    fn __clear__(&self) {
        let mut guard = self
            .declarations
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *guard = None;
    }
}

impl PreparedInput {
    pub(super) fn compile(&self, py: Python<'_>, query: &str) -> PyResult<String> {
        py.detach(|| {
            with_semantic_stack(|| compile_prepared(Cow::Borrowed(&self.input), query, true))
        })
        .map_err(|error| semantic_input_error(py, error))
    }

    pub(super) fn validate(&self, py: Python<'_>, query: &str) -> PyResult<Vec<String>> {
        py.detach(|| with_semantic_stack(|| validate_prepared(Cow::Borrowed(&self.input), query)))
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
    let mut active = HashSet::new();
    let mut visited = HashSet::new();
    let mut reusable = true;
    for root in roots.iter() {
        if !state.capture(&root, &base, 0, &mut active, &mut visited)? {
            reusable = false;
            break;
        }
        state.roots.push(root.unbind());
    }
    let json: String = serialize.call0()?.extract()?;
    let (input, references_only) = py
        .detach(|| {
            with_semantic_stack(|| {
                let input = SemanticInput::decode_scoped(&json, true)?;
                let references_only = input.references_only();
                Ok((input, references_only))
            })
        })
        .map_err(|error| semantic_input_error(py, error))?;
    Ok(PreparedInput {
        input,
        references_only,
        declarations: Mutex::new(reusable.then_some(state)),
    })
}
