#pragma once
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

// The engine owns its weights after loading. Calls on one engine must be serial.
void *sc_load(const uint8_t *model, uint32_t model_len, const uint8_t *vad, uint32_t vad_len);
void sc_drop(void *engine);
// Signed UTF-8 byte count, zero for silence, negative for cancellation or failure.
// All buffers and the optional callback context are borrowed for this call only.
int32_t sc_run(void *engine, const float *pcm, uint32_t samples, uint8_t *output, uint32_t capacity,
               int32_t (*cancelled)(void *), void *context);

#ifdef __cplusplus
}
#endif
