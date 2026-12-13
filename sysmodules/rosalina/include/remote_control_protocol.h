#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define RC_BATCH_MAX_STEPS 6
#define RC_INPUT_MAX_MS 10000

typedef struct
{
    uint32_t state[5];
    uint32_t holdMs;
    uint32_t afterMs;
} RcBatchStep;

typedef struct
{
    RcBatchStep steps[RC_BATCH_MAX_STEPS];
    size_t count;
} RcBatch;

extern const uint32_t rcNeutralPad[5];

typedef void (*RcPadApply)(const uint32_t *state);
typedef bool (*RcPadWait)(int fd, uint32_t ms);

bool RcBatch_Parse(RcBatch *batch, const char *args);
bool RcBatch_Run(const RcBatch *batch, RcPadApply apply, RcPadWait wait, int fd);

typedef struct
{
    uint32_t x1, y1, x2, y2, ms;
} RcDrag;

bool RcDrag_Parse(RcDrag *drag, const char *args);
bool RcDrag_Run(const RcDrag *drag, RcPadApply apply, RcPadWait wait, int fd);

typedef struct
{
    char bytes[512];
    size_t offset;
    size_t count;
} RcStream;

typedef int (*RcReceive)(int fd, void *data, size_t size, uint32_t timeoutMs);

int RcStream_Fill(RcStream *stream, RcReceive receive, int fd, uint32_t timeoutMs);
int RcStream_Read(RcStream *stream, RcReceive receive, int fd, void *data, size_t size, uint32_t timeoutMs);
int RcStream_ReadLine(RcStream *stream, RcReceive receive, int fd, char *line, size_t size, uint32_t timeoutMs);
