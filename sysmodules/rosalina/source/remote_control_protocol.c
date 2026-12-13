/* Remote control protocol helpers. Licensed under the GPLv3. */

#include <string.h>
#include "remote_control_protocol.h"

const uint32_t rcNeutralPad[5] = { 0x00000FFF, 0x02000000, 0x007FF7FF, 0x80800081, 0 };

static bool rcParseNumber(const char **cursor, uint32_t *out, uint32_t base)
{
    const char *p = *cursor;
    uint32_t value = 0;
    while(true)
    {
        uint32_t digit;
        if(*p >= '0' && *p <= '9')
            digit = (uint32_t)(*p - '0');
        else if(base == 16 && *p >= 'a' && *p <= 'f')
            digit = (uint32_t)(*p - 'a') + 10;
        else
            break;
        if(value > (UINT32_MAX - digit) / base)
            return false;
        value = value * base + digit;
        p++;
    }

    if(p == *cursor)
        return false;
    *cursor = p;
    *out = value;
    return true;
}

bool RcBatch_Parse(RcBatch *batch, const char *args)
{
    size_t count = 0;
    uint32_t totalMs = 0;
    batch->count = 0;

    do
    {
        if(count == RC_BATCH_MAX_STEPS)
            return false;

        RcBatchStep *step = &batch->steps[count];
        // The wire format leaves the analog pads and special buttons neutral.
        memcpy(step->state, rcNeutralPad, sizeof(step->state));
        if(!rcParseNumber(&args, &step->state[0], 16) || *args++ != ',' ||
           !rcParseNumber(&args, &step->state[1], 16) || *args++ != ',' ||
           !rcParseNumber(&args, &step->state[3], 16) || *args++ != ',' ||
           !rcParseNumber(&args, &step->holdMs, 10) || *args++ != ',' ||
           !rcParseNumber(&args, &step->afterMs, 10))
            return false;

        if(step->state[0] > rcNeutralPad[0] ||
           (step->state[1] != rcNeutralPad[1] && (step->state[1] >> 24) != 1) ||
           (step->state[3] & ~UINT32_C(0x00000600)) != rcNeutralPad[3] ||
           step->holdMs == 0 || step->holdMs > RC_INPUT_MAX_MS || step->afterMs > RC_INPUT_MAX_MS)
            return false;

        totalMs += step->holdMs + step->afterMs;
        if(totalMs > RC_INPUT_MAX_MS)
            return false;

        count++;
        if(*args == '\0')
        {
            batch->count = count;
            return true;
        }
    } while(*args++ == ' ');

    return false;
}

bool RcBatch_Run(const RcBatch *batch, RcPadApply apply, RcPadWait wait, int fd)
{
    if(!wait(fd, 0))
    {
        apply(rcNeutralPad);
        return false;
    }

    for(size_t i = 0; i < batch->count; i++)
    {
        const RcBatchStep *step = &batch->steps[i];
        apply(step->state);
        bool held = wait(fd, step->holdMs);
        apply(rcNeutralPad);
        if(!held || !wait(fd, step->afterMs))
            return false;
    }
    return true;
}

bool RcDrag_Parse(RcDrag *drag, const char *args)
{
    RcDrag parsed;
    if(!rcParseNumber(&args, &parsed.x1, 10) || *args++ != ' ' ||
       !rcParseNumber(&args, &parsed.y1, 10) || *args++ != ' ' ||
       !rcParseNumber(&args, &parsed.x2, 10) || *args++ != ' ' ||
       !rcParseNumber(&args, &parsed.y2, 10) || *args++ != ' ' ||
       !rcParseNumber(&args, &parsed.ms, 10) || *args != '\0')
        return false;

    if(parsed.x1 >= 320 || parsed.x2 >= 320 || parsed.y1 >= 240 || parsed.y2 >= 240 ||
       parsed.ms == 0 || parsed.ms > RC_INPUT_MAX_MS)
        return false;

    *drag = parsed;
    return true;
}

bool RcDrag_Run(const RcDrag *drag, RcPadApply apply, RcPadWait wait, int fd)
{
    bool connected = wait(fd, 0);
    uint32_t state[5];
    memcpy(state, rcNeutralPad, sizeof(state));

    // At roughly one sample per 60 Hz frame, hold both endpoints long enough
    // to be observed during ordinary drags.
    uint32_t samples = (drag->ms + 15) / 16;
    if(samples < 2)
        samples = 2;
    uint32_t elapsed = 0;
    for(uint32_t i = 0; connected && i < samples; i++)
    {
        uint32_t x = (drag->x1 * (samples - 1 - i) + drag->x2 * i) / (samples - 1);
        uint32_t y = (drag->y1 * (samples - 1 - i) + drag->y2 * i) / (samples - 1);
        state[1] = UINT32_C(0x01000000) | ((y * 4096 / 240) << 12) | (x * 4096 / 320);
        apply(state);

        uint32_t next = drag->ms * (i + 1) / samples;
        connected = wait(fd, next - elapsed);
        elapsed = next;
    }

    apply(rcNeutralPad);
    return connected;
}

int RcStream_Fill(RcStream *stream, RcReceive receive, int fd, uint32_t timeoutMs)
{
    if(stream->count == sizeof(stream->bytes))
        return 0;
    if(stream->offset != 0 && stream->count != 0)
        memmove(stream->bytes, stream->bytes + stream->offset, stream->count);
    stream->offset = 0;

    int n = receive(fd, stream->bytes + stream->count, sizeof(stream->bytes) - stream->count, timeoutMs);
    if(n > 0)
        stream->count += (size_t)n;
    return n;
}

static void rcStreamConsume(RcStream *stream, size_t size)
{
    stream->offset += size;
    stream->count -= size;
}

int RcStream_Read(RcStream *stream, RcReceive receive, int fd, void *data, size_t size, uint32_t timeoutMs)
{
    if(stream->count == 0)
        return receive(fd, data, size, timeoutMs);

    if(size > stream->count)
        size = stream->count;
    memcpy(data, stream->bytes + stream->offset, size);
    rcStreamConsume(stream, size);
    return (int)size;
}

int RcStream_ReadLine(RcStream *stream, RcReceive receive, int fd, char *line, size_t size, uint32_t timeoutMs)
{
    if(size == 0)
        return -1;

    size_t n = 0;
    while(true)
    {
        if(stream->count == 0 && RcStream_Fill(stream, receive, fd, timeoutMs) <= 0)
            return -1;

        const char *start = stream->bytes + stream->offset;
        const char *newline = memchr(start, '\n', stream->count);
        size_t length = newline == NULL ? stream->count : (size_t)(newline - start);
        // Reserve room for the string terminator and reject embedded NULs.
        if(length >= size - n || memchr(start, '\0', length) != NULL)
            return -1;

        memcpy(line + n, start, length);
        n += length;
        rcStreamConsume(stream, length + (newline != NULL));
        if(newline != NULL)
        {
            if(n > 0 && line[n - 1] == '\r')
                n--;
            line[n] = '\0';
            return (int)n;
        }
    }
}
