#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "remote_control_protocol.h"

#define BUTTON "ffe,2000000,80800081,1,0"

static void testBatchParsing(void)
{
    RcBatch batch;
    assert(RcBatch_Parse(&batch, BUTTON " " BUTTON " " BUTTON " " BUTTON " " BUTTON " " BUTTON));
    assert(batch.count == RC_BATCH_MAX_STEPS);
    assert(RcBatch_Parse(&batch, "fff,1000000,80800081,10000,0"));
    assert(batch.count == 1 && batch.steps[0].holdMs == 10000);
    assert(RcBatch_Parse(&batch, "ffe,1ffffff,80800681,11,9989"));
    assert(batch.count == 1 && batch.steps[0].holdMs == 11 && batch.steps[0].afterMs == 9989);
    const uint32_t expected[] = { 0xffe, 0x1ffffff, 0x7ff7ff, 0x80800681, 0 };
    assert(memcmp(batch.steps[0].state, expected, sizeof(expected)) == 0);

    static const char *invalid[] = {
        "",
        " " BUTTON,
        BUTTON " ",
        BUTTON "  " BUTTON,
        BUTTON "\t" BUTTON,
        BUTTON " " BUTTON " " BUTTON " " BUTTON " " BUTTON " " BUTTON " " BUTTON,
        BUTTON " fff,2000000,80800081,1",
        BUTTON ",0",
        BUTTON "oops",
        "ffe,2000000,80800081,0,0",
        "ffe,2000000,80800081,1,10000",
        "ffe,2000000,80800081,10001,0",
        "ffe,2000000,80800081,1,4294967296",
        "ffe,2000000,80800081,4294967296,0",
        BUTTON " ffe,2000000,80800081,10000,0",
        "0xffe,2000000,80800081,1,0",
        "-1,2000000,80800081,1,0",
        "+ffe,2000000,80800081,1,0",
        "FFE,2000000,80800081,1,0",
        "1000,2000000,80800081,1,0",
        "100000ffe,2000000,80800081,1,0",
        "ffe,2000001,80800081,1,0",
        "ffe,3000000,80800081,1,0",
        "ffe,0,80800081,1,0",
        "ffe,2000000,80800181,1,0",
        "ffe,2000000,80800881,1,0",
        "ffe,2000000,81800081,1,0",
        "ffe,2000000,80800080,1,0",
        "ffe,2000000,80800081,1,+0",
        "ffe,2000000,80800081,1,-1",
        "ffe,2000000,80800081,f,0",
        "ffe,2000000,80800081,,0",
    };
    for(size_t i = 0; i < sizeof(invalid) / sizeof(*invalid); i++)
    {
        assert(!RcBatch_Parse(&batch, invalid[i]));
        assert(batch.count == 0);
    }
}

static uint32_t applied[12][5];
static uint32_t waits[13];
static size_t appliedCount, waitCount, failWait;

static void apply(const uint32_t *state)
{
    assert(appliedCount < sizeof(applied) / sizeof(*applied));
    memcpy(applied[appliedCount++], state, sizeof(*applied));
}

static bool wait(int fd, uint32_t ms)
{
    assert(fd == 42 && waitCount < sizeof(waits) / sizeof(*waits));
    waits[waitCount++] = ms;
    return waitCount != failWait;
}

static void testBatchPlayback(void)
{
    RcBatch batch;
    assert(RcBatch_Parse(&batch, "ffe,1000000,80800281,40,70 ffd,2000000,80800481,80,0"));

    assert(RcBatch_Run(&batch, apply, wait, 42));
    const uint32_t expectedWaits[] = { 0, 40, 70, 80, 0 };
    assert(waitCount == sizeof(expectedWaits) / sizeof(*expectedWaits));
    assert(memcmp(waits, expectedWaits, sizeof(expectedWaits)) == 0);
    assert(appliedCount == 4);
    assert(memcmp(applied[0], batch.steps[0].state, sizeof(*applied)) == 0);
    assert(memcmp(applied[1], rcNeutralPad, sizeof(*applied)) == 0);
    assert(memcmp(applied[2], batch.steps[1].state, sizeof(*applied)) == 0);
    assert(memcmp(applied[3], rcNeutralPad, sizeof(*applied)) == 0);

    const size_t statesBeforeAbort[] = { 1, 2, 2, 4, 4 };
    for(size_t i = 0; i < sizeof(statesBeforeAbort) / sizeof(*statesBeforeAbort); i++)
    {
        appliedCount = 0;
        waitCount = 0;
        failWait = i + 1;
        assert(!RcBatch_Run(&batch, apply, wait, 42));
        assert(waitCount == failWait);
        assert(appliedCount == statesBeforeAbort[i]);
        assert(memcmp(applied[appliedCount - 1], rcNeutralPad, sizeof(*applied)) == 0);
    }
}

static void testDrag(void)
{
    RcDrag drag;
    assert(RcDrag_Parse(&drag, "0 239 319 0 10000"));
    assert(drag.x1 == 0 && drag.y1 == 239 && drag.x2 == 319 && drag.y2 == 0 && drag.ms == 10000);
    static const char *invalid[] = {
        "", "0 1 2 3", "0 1 2 3 4 5", "0 1 2  3 4", "0 1 2 3 4 ",
        "0 1 320 3 4", "0 1 2 240 4", "320 1 2 3 4", "0 240 2 3 4",
        "0 1 2 3 0", "0 1 2 3 10001", "0 1 2 3 4294967296",
        "-1 1 2 3 4", "0 1 +2 3 4", "0 1 2 0x3 4", "0 1 2 3 4abc",
    };
    for(size_t i = 0; i < sizeof(invalid) / sizeof(*invalid); i++)
        assert(!RcDrag_Parse(&drag, invalid[i]));

    assert(RcDrag_Parse(&drag, "319 0 0 239 64"));
    appliedCount = 0;
    waitCount = 0;
    failWait = 0;
    assert(RcDrag_Run(&drag, apply, wait, 42));
    const uint32_t expectedWaits[] = { 0, 16, 16, 16, 16 };
    assert(waitCount == sizeof(expectedWaits) / sizeof(*expectedWaits));
    assert(memcmp(waits, expectedWaits, sizeof(expectedWaits)) == 0);
    assert(appliedCount == 5);
    assert(applied[0][1] == 0x01000ff3);
    assert(applied[3][1] == 0x01fee000);
    for(size_t i = 0; i < appliedCount - 1; i++)
    {
        assert(applied[i][0] == rcNeutralPad[0]);
        assert(applied[i][2] == rcNeutralPad[2]);
        assert(applied[i][3] == rcNeutralPad[3]);
        assert(applied[i][4] == 0);
        assert(applied[i][1] >> 24 == 1);
        if(i > 0)
        {
            assert((applied[i][1] & 0xfff) < (applied[i - 1][1] & 0xfff));
            assert(applied[i][1] >> 12 > applied[i - 1][1] >> 12);
        }
    }
    assert(memcmp(applied[4], rcNeutralPad, sizeof(*applied)) == 0);

    for(failWait = 1; failWait <= 5; failWait++)
    {
        appliedCount = 0;
        waitCount = 0;
        assert(!RcDrag_Run(&drag, apply, wait, 42));
        assert(appliedCount == failWait && waitCount == failWait);
        assert(memcmp(applied[appliedCount - 1], rcNeutralPad, sizeof(*applied)) == 0);
    }

    assert(RcDrag_Parse(&drag, "0 0 319 239 1"));
    failWait = 0;
    appliedCount = 0;
    waitCount = 0;
    assert(RcDrag_Run(&drag, apply, wait, 42));
    assert(appliedCount == 3 && waits[1] + waits[2] == 1);
    assert(applied[0][1] == 0x01000000);
    assert(applied[1][1] == 0x01feeff3);
}

static const char *incoming;
static size_t remaining, chunkSize, reads;

static int receive(int fd, void *data, size_t size, uint32_t timeoutMs)
{
    assert(fd == 42 && timeoutMs == 300);
    reads++;
    if(size > remaining)
        size = remaining;
    if(size > chunkSize)
        size = chunkSize;
    memcpy(data, incoming, size);
    incoming += size;
    remaining -= size;
    return (int)size;
}

static void testReadAhead(void)
{
    static const char messages[] = "AUTH pass\r\nPUT 8 /x\n" "\0\xff\nPING\r" "INFO\n";
    const char expected[] = "\0\xff\nPING\r";
    for(chunkSize = 1; chunkSize < sizeof(messages); chunkSize++)
    {
        RcStream stream = {0};
        char line[320];
        incoming = messages;
        remaining = sizeof(messages) - 1;
        reads = 0;

        assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == 9);
        assert(strcmp(line, "AUTH pass") == 0);
        assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == 8);
        assert(strcmp(line, "PUT 8 /x") == 0);

        char payload[sizeof(expected) - 1];
        size_t received = 0;
        while(received < sizeof(payload))
        {
            int n = RcStream_Read(&stream, receive, 42, payload + received, sizeof(payload) - received, 300);
            assert(n > 0);
            received += (size_t)n;
        }
        assert(memcmp(payload, expected, sizeof(payload)) == 0);
        assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == 4);
        assert(strcmp(line, "INFO") == 0);
        if(chunkSize == sizeof(messages) - 1)
            assert(reads == 1);
        assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == -1);
    }

    // Read ahead with unread data remaining, as when another command arrives mid-batch.
    RcStream stream = {0};
    char line[32];
    static const char queued[] = "BATCH " BUTTON "\nPING\nINFO\n";
    incoming = queued;
    remaining = sizeof(queued) - 1;
    chunkSize = strlen("BATCH " BUTTON "\nPI");
    assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == (int)sizeof("BATCH " BUTTON) - 1);
    assert(strcmp(line, "BATCH " BUTTON) == 0);
    assert(stream.count == 2);
    assert(RcStream_Fill(&stream, receive, 42, 300) == 8);
    assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == 4);
    assert(strcmp(line, "PING") == 0);
    assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == 4);
    assert(strcmp(line, "INFO") == 0);
}

static void testLineValidation(void)
{
    static const char nulLine[] = "BATCH " BUTTON "\0suffix\n";
    RcStream stream = {0};
    char line[320];
    chunkSize = sizeof(line);
    incoming = nulLine;
    remaining = sizeof(nulLine) - 1;
    assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == -1);

    char exactLine[sizeof(line)];
    memset(exactLine, 'x', sizeof(exactLine));
    exactLine[sizeof(exactLine) - 1] = '\n';
    stream = (RcStream){0};
    chunkSize = sizeof(exactLine) - 1;
    incoming = exactLine;
    remaining = sizeof(exactLine);
    assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == (int)sizeof(line) - 1);

    char longLine[sizeof(line) + 1];
    memset(longLine, 'x', sizeof(longLine));
    longLine[sizeof(longLine) - 1] = '\n';
    stream = (RcStream){0};
    incoming = longLine;
    remaining = sizeof(longLine);
    assert(RcStream_ReadLine(&stream, receive, 42, line, sizeof(line), 300) == -1);
}

int main(void)
{
    testBatchParsing();
    testBatchPlayback();
    testDrag();
    testReadAhead();
    testLineValidation();
    puts("Remote control protocol tests passed");
    return 0;
}
