//! Shared one-thread recognizer. The hosts decode only canonical voice attachments.
use std::{panic::catch_unwind, ptr, slice};
use tinyasr::{Files, Models, SAMPLE_RATE, Transcription};

const MAX_SAMPLES: u32 = 301 * SAMPLE_RATE; // Includes AAC frame padding.
const MAX_TEXT: usize = 64 * 1024;

#[cfg(target_arch = "wasm32")]
mod buffers {
    use std::alloc::{Layout, alloc, dealloc};

    // JS passes byte counts for both PCM and byte buffers.
    #[unsafe(no_mangle)]
    pub extern "C" fn sc_alloc(bytes: u32) -> *mut u8 {
        if !(1..=48 * 1024 * 1024).contains(&bytes) {
            return std::ptr::null_mut();
        }
        let layout = Layout::from_size_align(bytes as usize, 4).unwrap();
        unsafe { alloc(layout) }
    }

    /// # Safety
    /// The caller must pass the pointer and byte count from one successful sc_alloc.
    #[unsafe(no_mangle)]
    pub unsafe extern "C" fn sc_free(p: *mut u8, bytes: u32) {
        if !p.is_null() {
            unsafe { dealloc(p, Layout::from_size_align(bytes as usize, 4).unwrap()) }
        }
    }
}

/// # Safety
/// Both pointers must reference readable bytes of the verified, uncompressed models.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sc_load(
    model: *const u8,
    model_len: u32,
    vad: *const u8,
    vad_len: u32,
) -> *mut Models {
    if model.is_null() || vad.is_null() || model_len != 38_257_705 || vad_len != 2_204_103 {
        return ptr::null_mut();
    }
    let files = Files {
        asr: unsafe { slice::from_raw_parts(model, model_len as usize) },
        vad: unsafe { slice::from_raw_parts(vad, vad_len as usize) },
    };
    match catch_unwind(|| Models::load(files)) {
        Ok(Ok(models)) => Box::into_raw(Box::new(models)),
        _ => ptr::null_mut(),
    }
}

/// # Safety
/// The handle must be live and unused, and must never be used after this call.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sc_drop(engine: *mut Models) {
    if !engine.is_null() {
        unsafe { drop(Box::from_raw(engine)) }
    }
}

fn recognize(models: &Models, pcm: &[f32], cancelled: impl Fn() -> bool) -> Option<String> {
    let mut pass = Transcription::new(models, "ru", 1).ok()?;
    let mut text = String::new();
    let mut chunks = pcm.chunks(30 * SAMPLE_RATE as usize).peekable();
    while let Some(chunk) = chunks.next() {
        if cancelled() || chunk.iter().any(|v| !v.is_finite()) {
            return None;
        }
        pass.push(chunk);
        if chunks.peek().is_none() {
            pass.finish();
        }
        for sentence in pass.by_ref() {
            if cancelled() {
                return None;
            }
            for word in sentence {
                if !word.join && !text.is_empty() {
                    text.push(' ');
                }
                text.push_str(&word.text);
                if text.len() > MAX_TEXT {
                    return None;
                }
            }
        }
    }
    Some(text)
}

/// # Safety
/// Use a live engine serially. PCM and output must be disjoint, valid buffers of the
/// specified sizes. An optional cancellation callback must remain live and never unwind.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn sc_run(
    engine: *mut Models,
    pcm: *const f32,
    samples: u32,
    output: *mut u8,
    capacity: u32,
    #[cfg(not(target_arch = "wasm32"))] cancelled: Option<
        extern "C" fn(*mut std::ffi::c_void) -> i32,
    >,
    #[cfg(not(target_arch = "wasm32"))] context: *mut std::ffi::c_void,
) -> i32 {
    if engine.is_null()
        || pcm.is_null()
        || output.is_null()
        || !(1..=MAX_SAMPLES).contains(&samples)
    {
        return -1;
    }
    #[cfg(not(target_arch = "wasm32"))]
    let stop = || cancelled.is_some_and(|check| check(context) != 0);
    #[cfg(target_arch = "wasm32")]
    let stop = || false; // Cancellation terminates the dedicated worker.
    let input = unsafe { slice::from_raw_parts(pcm, samples as usize) };
    let Ok(Some(text)) = catch_unwind(std::panic::AssertUnwindSafe(|| {
        recognize(unsafe { &*engine }, input, stop)
    })) else {
        return -1;
    };
    let text = text.trim();
    if text.len() > capacity as usize || text.contains('\0') || stop() {
        return -1;
    }
    unsafe { ptr::copy_nonoverlapping(text.as_ptr(), output, text.len()) };
    text.len() as i32
}
