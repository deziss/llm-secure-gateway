//! Optional PyO3 acceleration kernels for LLM Secure Gateway.
//!
//! Every exported function and class has a byte/behavior-compatible pure-Python
//! fallback in ``llm_gateway.rust_core``.

use blake2::digest::consts::{U16, U8};
use blake2::{Blake2b, Digest};
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use regex::{RegexSet, RegexSetBuilder};

type Blake2b128 = Blake2b<U16>;
type Blake2b64 = Blake2b<U8>;

/// Inputs at or above this byte length release the Python GIL during regex scans.
const GIL_RELEASE_THRESHOLD: usize = 4096;

const HEX_CHARS: &[u8; 16] = b"0123456789abcdef";

fn bytes_to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX_CHARS[(b >> 4) as usize] as char);
        out.push(HEX_CHARS[(b & 0x0f) as usize] as char);
    }
    out
}

/// Length-prefixed BLAKE2b-128 digest matching ``prefix_aware._h(*parts).hex()``.
///
/// Each part is preceded by its length encoded as a 4-byte big-endian unsigned
/// integer, then hashed with BLAKE2b (16-byte digest) and returned as lowercase hex.
#[pyfunction]
fn blake2b_parts(parts: Vec<Vec<u8>>) -> PyResult<String> {
    let mut hasher = Blake2b128::new();
    for part in &parts {
        let len = u32::try_from(part.len())
            .map_err(|_| PyOverflowError::new_err("part length exceeds 4-byte unsigned integer"))?;
        hasher.update(len.to_be_bytes());
        hasher.update(part);
    }
    let digest = hasher.finalize();
    Ok(bytes_to_hex(&digest))
}

/// Weighted rendezvous (HRW) score matching ``prefix_aware.rendezvous_rank``.
///
/// Formula:
///   d = blake2b(f"{key}|{name}".encode("utf-8"), digest_size=8).digest()
///   u = (int.from_bytes(d, "big") + 1) / (2**64 + 1)
///   score = -weight / ln(u)
#[pyfunction]
fn rendezvous_rank(key: &str, name: &str, weight: f64) -> f64 {
    let mut hasher = Blake2b64::new();
    hasher.update(key.as_bytes());
    hasher.update(b"|");
    hasher.update(name.as_bytes());
    let digest = hasher.finalize();

    let mut raw = [0u8; 8];
    raw.copy_from_slice(&digest[..8]);
    let n = u64::from_be_bytes(raw) as u128;
    let u = ((n + 1) as f64) / (((1u128 << 64) + 1) as f64);
    -weight / u.ln()
}

/// Compiled multi-pattern scanner backed by ``regex::RegexSet``.
///
/// Guarantees linear-time matching with no backtracking and releases the GIL
/// for inputs of at least ``GIL_RELEASE_THRESHOLD`` bytes.
#[pyclass(frozen)]
struct RegexSetScanner {
    set: RegexSet,
}

#[pymethods]
impl RegexSetScanner {
    #[new]
    #[pyo3(signature = (patterns, ignore_case = false))]
    fn new(patterns: Vec<String>, ignore_case: bool) -> PyResult<Self> {
        let set = RegexSetBuilder::new(&patterns)
            .case_insensitive(ignore_case)
            .build()
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
        Ok(Self { set })
    }

    /// Return ``True`` if any pattern in the set matches ``text``.
    fn is_match(&self, py: Python<'_>, text: &str) -> bool {
        if text.len() >= GIL_RELEASE_THRESHOLD {
            py.allow_threads(|| self.set.is_match(text))
        } else {
            self.set.is_match(text)
        }
    }

    /// Return sorted indices of all patterns in the set that match ``text``.
    fn match_indices(&self, py: Python<'_>, text: &str) -> Vec<usize> {
        if text.len() >= GIL_RELEASE_THRESHOLD {
            py.allow_threads(|| self.set.matches(text).into_iter().collect())
        } else {
            self.set.matches(text).into_iter().collect()
        }
    }

    fn __len__(&self) -> usize {
        self.set.len()
    }
}

/// Fast zero-allocation scanner checking if a byte chunk has an SSE ``data:`` line.
///
/// Splits on standard SSE line terminators (LF, CRLF, CR) and matches lines
/// starting at column 0 with ``b"data:"``.
#[pyfunction]
fn has_sse_data_line(chunk: &[u8]) -> bool {
    if chunk.len() < 5 {
        return false;
    }
    chunk
        .split(|&b| b == b'\n' || b == b'\r')
        .any(|line| line.starts_with(b"data:"))
}

/// Crate version string from ``Cargo.toml``.
#[pyfunction]
fn version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}

#[pymodule]
fn llm_gateway_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(blake2b_parts, m)?)?;
    m.add_function(wrap_pyfunction!(rendezvous_rank, m)?)?;
    m.add_function(wrap_pyfunction!(has_sse_data_line, m)?)?;
    m.add_function(wrap_pyfunction!(version, m)?)?;
    m.add_class::<RegexSetScanner>()?;
    Ok(())
}
