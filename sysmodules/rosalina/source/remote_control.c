/*
*   Remote control server for Rosalina (unofficial addition, not part of upstream Luma3DS).
*   Licensed under the GPLv3, like the rest of Luma3DS.
*
*   Line-based TCP protocol (port 4955). Every reply starts with "OK" or "ERR".
*     AUTH <password>            must be the first command
*     PING                       -> OK pong
*     INFO                       -> OK key=value ...
*     SHOTR TOP|BOT|TOPR         -> OK <width> 240\n + framed BGR blocks
*     SHOT TOP|BOT|TOPR          -> OK <n>\n + <n> bytes BMP
*     LS <path>                  -> OK\n + lines "d|f <size> <name>" + ".\n"
*     GET <path>                 -> OK <n>\n + <n> bytes
*     PUT <n> <path>\n + <n> bytes -> OK
*     MKDIR|RM|RMDIR <path>      -> OK
*     MV <src>\t<dst>            -> OK
*     INPUT ON|FULL|OFF               -> starts/stops InputRedirection (UDP port 4950)
*     BATCH <hid,touch,ir,hold_ms,after_ms> [...] -> OK after local playback
*     DRAG <x1> <y1> <x2> <y2> <ms> -> OK after local touch drag
*     REBOOT                     -> OK, then hardware reset
*     QUIT
*   Paths are on the SD card, ASCII only.
*/

#include <3ds.h>
#include <arpa/inet.h>
#include <string.h>
#include "remote_control.h"
#include "remote_control_protocol.h"
#include "remote_rle.h"
#include "minisoc.h"
#include "sock_util.h"
#include "MyThread.h"
#include "ifile.h"
#include "draw.h"
#include "fmt.h"
#include "menu.h"
#include "memory.h"
#include "input_redirection.h"
#include "sleep.h"
#include "menus/miscellaneous.h"

#define RC_IDLE_TIMEOUT_MS  (10 * 60 * 1000)
#define RC_AUTH_TIMEOUT_MS  (10 * 1000)
#define RC_BUF_SIZE         0x2400
#define RC_ERR_NO_PASSWORD  ((Result)0xE0000001)
#define RC_MENU_INDEX       7

enum { RC_OFF = 0, RC_WAITING, RC_LISTENING, RC_CONNECTED, RC_ERROR };

extern bool preTerminationRequested;

bool remoteControlEnabled = false;

static MyThread rcThread;
static bool rcThreadCreated = false;
static bool rcBootMode = false;
static u8 CTR_ALIGN(8) rcThreadStack[0x3000];
static u8 CTR_ALIGN(8) rcBuf[RC_BUF_SIZE];
static RcStream rcStream;
static char rcLine[320];
static char rcPassword[64];
static bool rcAutostart = false;
static volatile u32 rcState = RC_OFF;
static volatile Result rcLastError = 0;
static volatile u32 rcIp = 0;

static inline bool rcShouldStop(void)
{
    return !remoteControlEnabled || preTerminationRequested;
}

static void rcSleepUnlessStopped(u32 ms)
{
    for(u32 t = 0; t < ms && !rcShouldStop(); t += 100)
        svcSleepThread(100 * 1000 * 1000LL);
}

/* ---------------------------------------------------------------- config */

static Result rcLoadConfig(void)
{
    IFile f = {0};
    u64 total = 0;
    char cfg[200];

    Result res = IFile_Open(&f, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), fsMakePath(PATH_ASCII, REMOTE_CONTROL_CFG_PATH), FS_OPEN_READ);
    if(R_FAILED(res))
        return res;
    res = IFile_Read(&f, &total, cfg, sizeof(cfg) - 1);
    IFile_Close(&f);
    if(R_FAILED(res))
        return res;

    cfg[total] = 0;
    rcPassword[0] = 0;
    rcAutostart = false;

    char *line = cfg;
    while(*line != 0)
    {
        char *end = line;
        while(*end != 0 && *end != '\n' && *end != '\r')
            end++;
        char saved = *end;
        *end = 0;

        if(strncmp(line, "password=", 9) == 0)
        {
            strncpy(rcPassword, line + 9, sizeof(rcPassword) - 1);
            rcPassword[sizeof(rcPassword) - 1] = 0;
        }
        else if(strcmp(line, "autostart=1") == 0)
            rcAutostart = true;

        if(saved == 0)
            break;
        line = end + 1;
    }

    return strlen(rcPassword) >= 4 ? 0 : RC_ERR_NO_PASSWORD;
}

/* --------------------------------------------------------------- sockets */

// 1: readable, 0: timeout or stop requested, -1: error or disconnect
static int rcWaitReadable(int fd, u32 timeoutMs)
{
    u32 waited = 0;
    while(!rcShouldStop())
    {
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLIN;
        pfd.revents = 0;

        int r = socPoll(&pfd, 1, 100);
        if(r < 0)
            return -1;
        if(r > 0)
        {
            if((pfd.revents & (POLLERR | POLLNVAL)) ||
               ((pfd.revents & POLLHUP) && !(pfd.revents & POLLIN)))
                return -1;
            if(pfd.revents & POLLIN)
                return 1;
            return -1;
        }

        waited += 100;
        if(waited >= timeoutMs)
            return 0;
        if((waited % 5000) == 0 && !Wifi__IsConnected())
            return -1;
    }
    return 0;
}

// 1: writable, 0: timeout or stop requested, -1: error or disconnect
static int rcWaitWritable(int fd, u32 timeoutMs)
{
    u32 waited = 0;
    while(!rcShouldStop())
    {
        struct pollfd pfd;
        pfd.fd = fd;
        pfd.events = POLLOUT;
        pfd.revents = 0;

        int r = socPoll(&pfd, 1, 100);
        if(r < 0)
            return -1;
        if(r > 0)
        {
            if(pfd.revents & (POLLERR | POLLHUP | POLLNVAL))
                return -1;
            if(pfd.revents & POLLOUT)
                return 1;
            return -1;
        }

        waited += 100;
        if(waited >= timeoutMs)
            return 0;
        if((waited % 5000) == 0 && !Wifi__IsConnected())
            return -1;
    }
    return 0;
}

static bool rcSendAll(int fd, const void *data, u32 len)
{
    const u8 *p = (const u8 *)data;
    while(len > 0)
    {
        if(rcWaitWritable(fd, 30 * 1000) != 1)
            return false;
        u32 chunk = len > 0x1F00 ? 0x1F00 : len;
        int n = socSend(fd, p, chunk, 0);
        if(n <= 0)
            return false;
        p += n;
        len -= (u32)n;
    }
    return true;
}

static bool rcSendStr(int fd, const char *s)
{
    return rcSendAll(fd, s, strlen(s));
}

static bool rcSendErr(int fd, Result res, const char *what)
{
    char msg[96];
    sprintf(msg, "ERR %s 0x%08lx\n", what, (u32)res);
    return rcSendStr(fd, msg);
}

// >0: bytes received, <=0: closed, error, timeout or stop
static int rcRecvSome(int fd, void *buf, size_t len, u32 timeoutMs)
{
    if(rcWaitReadable(fd, timeoutMs) != 1)
        return -1;
    if(len > 0x1F00)
        len = 0x1F00;
    return socRecv(fd, buf, len, 0);
}

/* ------------------------------------------------------------ screenshot */

// Split the existing scratch space into raw and encoded blocks, reserving
// a pair of little-endian lengths before each for a single send per chunk.
static bool rcSendRle(int fd, bool top, bool left, u32 width)
{
    char hdr[32];
    sprintf(hdr, "OK %lu 240\n", width);
    if(!rcSendStr(fd, hdr))
        return false;

    svcFlushEntireDataCache();
    u8 *raw = rcBuf + 4;
    u8 *encoded = raw + RC_BUF_SIZE / 2;
    u32 stride = 3 * width;
    u32 lines = (RC_BUF_SIZE / 2 - 4) / stride;
    for(u32 y = 0; y < 240; y += lines)
    {
        u32 n = 240 - y < lines ? 240 - y : lines;
        // Transfer each native line once. The client doubles rows in wide mode.
        Draw_ConvertFrameBufferLines((u8 *)((u32)raw - y * stride), width, y, n, 1, top, left);
        u32 size = n * stride;
        u32 packed = RcRle_Encode(encoded, raw, size);
        u8 *block = (packed < size ? encoded : raw) - 4;
        u16 lengths[2] = { (u16)size, (u16)packed };
        memcpy(block, lengths, sizeof(lengths));
        if(!rcSendAll(fd, block, packed + 4))
            return false;
    }
    return true;
}

static bool rcSendScreenshot(int fd, bool top, bool left, bool rle)
{
    bool is3d;
    u32 width;
    char hdr[32];

    Draw_GetCurrentScreenInfo(&width, &is3d, top);
    if(top && !left && !(is3d && Draw_GetCurrentFramebufferAddress(true, true) != Draw_GetCurrentFramebufferAddress(true, false)))
        return rcSendStr(fd, "ERR not-3d\n");

    if(rle)
        return rcSendRle(fd, top, left, width);

    u32 scale = width > 400 ? 2 : 1;
    u32 lineSize = 3 * width;
    u32 dataSize = lineSize * 240 * scale;

    sprintf(hdr, "OK %lu\n", 0x40 + dataSize);
    if(!rcSendStr(fd, hdr))
        return false;

    Draw_CreateBitmapHeader(rcBuf, width, 240 * scale);
    if(!rcSendAll(fd, rcBuf, 0x40))
        return false;

    svcFlushEntireDataCache();

    u32 chunkLines = RC_BUF_SIZE / (lineSize * scale);
    for(u32 y = 0; y < 240; y += chunkLines)
    {
        u32 n = (240 - y) < chunkLines ? (240 - y) : chunkLines;
        // The converter writes at an offset computed from the absolute line number,
        // so shift the destination back to make line y land at the start of rcBuf.
        u8 *dst = (u8 *)((u32)rcBuf - y * lineSize * scale);
        Draw_ConvertFrameBufferLines(dst, width, y, n, scale, top, left);
        if(!rcSendAll(fd, rcBuf, lineSize * scale * n))
            return false;
    }
    return true;
}

/* ------------------------------------------------------------ filesystem */

static Result rcOpenSd(FS_Archive *archive)
{
    return FSUSER_OpenArchive(archive, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""));
}

static bool rcSendList(int fd, const char *path)
{
    FS_Archive archive;
    Handle dir;
    Result res = rcOpenSd(&archive);
    if(R_FAILED(res))
        return rcSendErr(fd, res, "archive");

    res = FSUSER_OpenDirectory(&dir, archive, fsMakePath(PATH_ASCII, path));
    if(R_FAILED(res))
    {
        FSUSER_CloseArchive(archive);
        return rcSendErr(fd, res, "opendir");
    }

    bool ok = rcSendStr(fd, "OK\n");
    FS_DirectoryEntry entry;
    while(ok)
    {
        u32 count = 0;
        res = FSDIR_Read(dir, &count, 1, &entry);
        if(R_FAILED(res) || count == 0)
            break;

        u8 *name = rcBuf + 64;
        ssize_t units = utf16_to_utf8(name, entry.name, RC_BUF_SIZE - 128);
        if(units <= 0)
            continue;
        name[units] = 0;

        sprintf((char *)rcBuf, "%c %llu ", (entry.attributes & FS_ATTRIBUTE_DIRECTORY) ? 'd' : 'f', entry.fileSize);
        ok = rcSendStr(fd, (const char *)rcBuf) && rcSendAll(fd, name, (u32)units) && rcSendStr(fd, "\n");
    }

    FSDIR_Close(dir);
    FSUSER_CloseArchive(archive);
    return ok && rcSendStr(fd, ".\n");
}

static bool rcSendFile(int fd, const char *path)
{
    IFile f = {0};
    u64 size = 0, total = 0;
    char hdr[48];

    Result res = IFile_Open(&f, ARCHIVE_SDMC, fsMakePath(PATH_EMPTY, ""), fsMakePath(PATH_ASCII, path), FS_OPEN_READ);
    if(R_FAILED(res))
        return rcSendErr(fd, res, "open");
    res = IFile_GetSize(&f, &size);
    if(R_FAILED(res))
    {
        IFile_Close(&f);
        return rcSendErr(fd, res, "size");
    }

    sprintf(hdr, "OK %llu\n", size);
    bool ok = rcSendStr(fd, hdr);
    u64 sent = 0;
    while(ok && sent < size)
    {
        // Never send more than announced: the file may grow during the transfer
        // (a log being appended to), which would desync the protocol.
        u64 left = size - sent;
        res = IFile_Read(&f, &total, rcBuf, left < RC_BUF_SIZE ? (u32)left : RC_BUF_SIZE);
        if(R_FAILED(res) || total == 0)
        {
            ok = false; // stream is now out of sync, the connection gets closed
            break;
        }
        ok = rcSendAll(fd, rcBuf, (u32)total);
        sent += total;
    }
    IFile_Close(&f);
    return ok;
}

// "PUT <size> <path>", followed by <size> raw bytes
static bool rcReceiveFile(int fd, char *args)
{
    bool parsed = false;
    char *path = NULL;
    u64 size = xstrtoull(args, &path, 10, false, &parsed);
    if(!parsed || path == NULL || *path != ' ')
    {
        // Payload size unknown, so the stream can't be resynchronized: close the connection.
        rcSendStr(fd, "ERR syntax\n");
        return false;
    }
    path++;

    FS_Archive archive = 0;
    IFile f = {0};
    u64 total = 0;
    bool archiveOpen = false, fileOpen = false;

    Result res = rcOpenSd(&archive);
    if(R_SUCCEEDED(res))
    {
        archiveOpen = true;
        FSUSER_DeleteFile(archive, fsMakePath(PATH_ASCII, path));
        res = IFile_OpenFromArchive(&f, archive, fsMakePath(PATH_ASCII, path), FS_OPEN_CREATE | FS_OPEN_WRITE);
        fileOpen = R_SUCCEEDED(res);
    }

    // Always drain the payload, even if the file could not be opened, to keep the stream in sync.
    bool streamOk = true;
    u64 received = 0;
    while(received < size)
    {
        u64 left = size - received;
        int n = RcStream_Read(&rcStream, rcRecvSome, fd, rcBuf,
                              left < RC_BUF_SIZE ? (u32)left : RC_BUF_SIZE, 30 * 1000);
        if(n <= 0)
        {
            streamOk = false;
            break;
        }
        if(R_SUCCEEDED(res))
            res = IFile_Write(&f, &total, rcBuf, (u32)n, 0);
        received += (u32)n;
    }

    if(fileOpen)
        IFile_Close(&f);
    if(archiveOpen)
        FSUSER_CloseArchive(archive);

    if(!streamOk)
        return false;
    return R_SUCCEEDED(res) ? rcSendStr(fd, "OK\n") : rcSendErr(fd, res, "write");
}

enum { RC_FS_MKDIR, RC_FS_RM, RC_FS_RMDIR, RC_FS_MV };

static bool rcFsOp(int fd, int op, char *args)
{
    FS_Archive archive;
    Result res = rcOpenSd(&archive);
    if(R_FAILED(res))
        return rcSendErr(fd, res, "archive");

    switch(op)
    {
        case RC_FS_MKDIR:
            res = FSUSER_CreateDirectory(archive, fsMakePath(PATH_ASCII, args), 0);
            break;
        case RC_FS_RM:
            res = FSUSER_DeleteFile(archive, fsMakePath(PATH_ASCII, args));
            break;
        case RC_FS_RMDIR:
            res = FSUSER_DeleteDirectoryRecursively(archive, fsMakePath(PATH_ASCII, args));
            break;
        case RC_FS_MV:
        {
            char *dst = strchr(args, '\t');
            if(dst == NULL)
            {
                res = (Result)0xE0000002;
                break;
            }
            *dst++ = 0;
            res = FSUSER_RenameFile(archive, fsMakePath(PATH_ASCII, args), archive, fsMakePath(PATH_ASCII, dst));
            if(R_FAILED(res)) // maybe it's a directory
                res = FSUSER_RenameDirectory(archive, fsMakePath(PATH_ASCII, args), archive, fsMakePath(PATH_ASCII, dst));
            break;
        }
        default:
            break;
    }

    FSUSER_CloseArchive(archive);
    return R_SUCCEEDED(res) ? rcSendStr(fd, "OK\n") : rcSendErr(fd, res, "fs");
}

/* ----------------------------------------------------------------- input */

static void rcUpdateInputMenuTitle(void)
{
    miscellaneousMenu.items[2].title = inputRedirectionEnabled ? "Stop InputRedirection" : "Start InputRedirection";
}

// Same sequence as MiscellaneousMenu_InputRedirection, without the UI.
static Result rcStartInputRedirection(bool requestIr)
{
    if(inputRedirectionEnabled)
        return InputRedirection_ConfigurePatches(true, requestIr);

    bool registered = false;
    Result res = srvIsServiceRegistered(&registered, "soc:U");
    if(R_FAILED(res) || !registered)
        return R_FAILED(res) ? res : (Result)0xE0000003;
    if(isN3DS && requestIr)
    {
        res = srvIsServiceRegistered(&registered, "ir:rst");
        if(R_FAILED(res) || !registered)
            return R_FAILED(res) ? res : (Result)0xE0000004;
    }

    res = InputRedirection_ConfigurePatches(true, requestIr);
    if(R_FAILED(res))
        return res;

    res = svcCreateEvent(&inputRedirectionThreadStartedEvent, RESET_STICKY);
    if(R_SUCCEEDED(res))
    {
        inputRedirectionCreateThread();
        res = svcWaitSynchronization(inputRedirectionThreadStartedEvent, 10 * 1000 * 1000 * 1000LL);
        if(res == 0)
            res = (Result)inputRedirectionStartResult;

        if(res != 0)
        {
            svcCloseHandle(inputRedirectionThreadStartedEvent);
            InputRedirection_SetPatches(false);
            inputRedirectionEnabled = false;
        }
        inputRedirectionStartResult = 0;
    }
    else
        InputRedirection_SetPatches(false);

    rcUpdateInputMenuTitle();
    return res;
}

static Result rcStopInputRedirection(void)
{
    Result res = InputRedirection_Disable(5 * 1000 * 1000 * 1000LL);
    rcUpdateInputMenuTitle();
    return res;
}

// "PAD <hid> <touch> <circle> <ir> <special> <ms>" (first five in hex).
// Applies the state, holds it for <ms> milliseconds timed on the console, then
// releases everything. With ms=0 the state is kept until the next PAD command.
static bool rcPad(int fd, char *args)
{
    u32 state[5];
    char *p = args;
    bool ok = true;

    for(u32 i = 0; i < 5 && ok; i++)
    {
        state[i] = (u32)xstrtoul(p, &p, 16, true, &ok);
        while(*p == ' ')
            p++;
    }
    u32 ms = ok ? (u32)xstrtoul(p, &p, 10, false, &ok) : 0;
    if(!ok)
        return rcSendStr(fd, "ERR syntax\n");
    if(ms > RC_INPUT_MAX_MS)
        ms = RC_INPUT_MAX_MS;

    Result res = rcStartInputRedirection(state[3] != rcNeutralPad[3]);
    if(R_FAILED(res))
        return rcSendErr(fd, res, "input");

    InputRedirection_SetRemoteState(state);
    if(ms > 0)
    {
        rcSleepUnlessStopped(ms);
        InputRedirection_SetRemoteState(rcNeutralPad);
    }
    return !rcShouldStop() && rcSendStr(fd, "OK\n");
}

static int rcRecvReady(int fd, void *data, size_t size, u32 timeoutMs)
{
    (void)timeoutMs;
    return socRecv(fd, data, size, 0);
}

static bool rcWaitBatch(int fd, u32 ms)
{
    u64 deadline = svcGetSystemTick() + (u64)ms * SYSCLOCK_ARM11 / 1000;
    u64 now = svcGetSystemTick();
    do
    {
        if(rcShouldStop() || !inputRedirectionEnabled || Sleep__IsSleeping())
            return false;

        u64 ticks = now < deadline ? deadline - now : 0;
        u32 timeoutMs = (u32)((ticks * 1000 + SYSCLOCK_ARM11 - 1) / SYSCLOCK_ARM11);
        if(timeoutMs > 25)
            timeoutMs = 25;

        bool haveSpace = rcStream.count < sizeof(rcStream.bytes);
        struct pollfd pfd = { .fd = fd, .events = haveSpace ? POLLIN : 0 };
        int result = socPoll(&pfd, 1, (int)timeoutMs);
        if(result < 0 || (pfd.revents & (POLLERR | POLLHUP | POLLNVAL)))
            return false;

        // Read ahead to detect EOF while preserving any queued commands or PUT data.
        if(haveSpace && (pfd.revents & POLLIN) && RcStream_Fill(&rcStream, rcRecvReady, fd, 0) <= 0)
            return false;

        now = svcGetSystemTick();
    } while(now < deadline);
    return !rcShouldStop() && inputRedirectionEnabled && !Sleep__IsSleeping();
}

static bool rcBatch(int fd, const char *args)
{
    RcBatch batch;
    if(!RcBatch_Parse(&batch, args))
        return rcSendStr(fd, "ERR syntax\n");

    bool requestIr = false;
    for(size_t i = 0; i < batch.count; i++)
        requestIr |= batch.steps[i].state[3] != rcNeutralPad[3];
    Result res = rcStartInputRedirection(requestIr);
    if(R_FAILED(res))
        return rcSendErr(fd, res, "input");

    InputRedirection_SetLocalBatchActive(true);
    bool completed = RcBatch_Run(&batch, InputRedirection_SetLocalBatchState, rcWaitBatch, fd);
    InputRedirection_SetLocalBatchActive(false);
    return completed && rcSendStr(fd, "OK\n");
}

static bool rcDrag(int fd, const char *args)
{
    RcDrag drag;
    if(!RcDrag_Parse(&drag, args))
        return rcSendStr(fd, "ERR syntax\n");

    Result res = rcStartInputRedirection(false);
    if(R_FAILED(res))
        return rcSendErr(fd, res, "input");

    InputRedirection_SetLocalBatchActive(true);
    bool completed = RcDrag_Run(&drag, InputRedirection_SetLocalBatchState, rcWaitBatch, fd);
    InputRedirection_SetLocalBatchActive(false);
    return completed && rcSendStr(fd, "OK\n");
}

/* --------------------------------------------------------------- session */

static bool rcSendInfo(int fd)
{
    bool is3d;
    u32 topWidth;
    Draw_GetCurrentScreenInfo(&topWidth, &is3d, true);

    char msg[128];
    sprintf(msg, "OK n3ds=%d top=%lu 3d=%d input=%d port=%d ver=3 batch=1 rle=1 drag=1 hid_only=1\n",
            isN3DS ? 1 : 0, topWidth, is3d ? 1 : 0, inputRedirectionEnabled ? 1 : 0, REMOTE_CONTROL_PORT);
    return rcSendStr(fd, msg);
}

#include "rc_system.inc"

// Returns false when the connection should be closed.
static bool rcHandleCommand(int fd, char *line)
{
    char *args = strchr(line, ' ');
    if(args != NULL)
        *args++ = 0;
    else
        args = line + strlen(line);

    if(strcmp(line, "PING") == 0)
        return rcSendStr(fd, "OK pong\n");
    else if(strcmp(line, "INFO") == 0)
        return rcSendInfo(fd);
    else if(strcmp(line, "INPUTSTATE") == 0)
    {
        u32 state[12];
        char msg[256];
        InputRedirection_GetState(state);
        sprintf(msg, "OK enabled=%u hid_patch=%lu ir_patch=%lu batch=%lu "
                "hid=%08lx touch=%08lx circle=%08lx native_touch=%08lx native_circle=%08lx "
                "remote_hid=%08lx remote_touch=%08lx remote_circle=%08lx remote_ir=%08lx\n",
                inputRedirectionEnabled, state[9], state[10], state[11],
                state[0], state[1], state[2], state[3], state[4],
                state[5], state[6], state[7], state[8]);
        return rcSendStr(fd, msg);
    }
    else if(strcmp(line, "SHOT") == 0 || strcmp(line, "SHOTR") == 0)
    {
        bool rle = line[4] == 'R';
        if(strcmp(args, "TOP") == 0)
            return rcSendScreenshot(fd, true, true, rle);
        else if(strcmp(args, "TOPR") == 0)
            return rcSendScreenshot(fd, true, false, rle);
        else if(strcmp(args, "BOT") == 0)
            return rcSendScreenshot(fd, false, true, rle);
        return rcSendStr(fd, "ERR syntax\n");
    }
    else if(strcmp(line, "LS") == 0)
        return rcSendList(fd, *args ? args : "/");
    else if(strcmp(line, "GET") == 0)
        return rcSendFile(fd, args);
    else if(strcmp(line, "PUT") == 0)
        return rcReceiveFile(fd, args);
    else if(strcmp(line, "MKDIR") == 0)
        return rcFsOp(fd, RC_FS_MKDIR, args);
    else if(strcmp(line, "RM") == 0)
        return rcFsOp(fd, RC_FS_RM, args);
    else if(strcmp(line, "RMDIR") == 0)
        return rcFsOp(fd, RC_FS_RMDIR, args);
    else if(strcmp(line, "MV") == 0)
        return rcFsOp(fd, RC_FS_MV, args);
    else if(strcmp(line, "INPUT") == 0)
    {
        Result res;
        if(strcmp(args, "ON") == 0)
            res = rcStartInputRedirection(false);
        else if(strcmp(args, "FULL") == 0)
            res = rcStartInputRedirection(true);
        else if(strcmp(args, "OFF") == 0)
            res = rcStopInputRedirection();
        else
            return rcSendStr(fd, "ERR syntax\n");
        return R_SUCCEEDED(res) ? rcSendStr(fd, "OK\n") : rcSendErr(fd, res, "input");
    }
    else if(strcmp(line, "PAD") == 0)
        return rcPad(fd, args);
    else if(strcmp(line, "BATCH") == 0)
        return rcBatch(fd, args);
    else if(strcmp(line, "DRAG") == 0)
        return rcDrag(fd, args);
    else if(strcmp(line, "REBOOT") == 0)
    {
        rcSendStr(fd, "OK\n");
        svcSleepThread(200 * 1000 * 1000LL);
        APT_HardwareResetAsync();
        return false;
    }
    else if(strcmp(line, "QUIT") == 0)
    {
        rcSendStr(fd, "OK bye\n");
        return false;
    }

    int sys = rcSystemCommand(fd, line, args);
    if(sys >= 0)
        return sys != 0;

    return rcSendStr(fd, "ERR unknown\n");
}

static void rcServeClient(int fd)
{
    rcStream.offset = 0;
    rcStream.count = 0;
    if(RcStream_ReadLine(&rcStream, rcRecvSome, fd, rcLine, sizeof(rcLine), RC_AUTH_TIMEOUT_MS) < 0)
        return;
    if(strncmp(rcLine, "AUTH ", 5) != 0 || strcmp(rcLine + 5, rcPassword) != 0)
    {
        svcSleepThread(1000 * 1000 * 1000LL); // slow down guessing
        rcSendStr(fd, "ERR auth\n");
        return;
    }
    if(!rcSendStr(fd, "OK rosalina-rc 1\n"))
        return;

    while(!rcShouldStop())
    {
        if(RcStream_ReadLine(&rcStream, rcRecvSome, fd, rcLine, sizeof(rcLine), RC_IDLE_TIMEOUT_MS) < 0)
            return;
        if(!rcHandleCommand(fd, rcLine))
            return;
    }
}

/* ---------------------------------------------------------------- thread */

static void rcUpdateMenuTitle(void)
{
    miscellaneousMenu.items[RC_MENU_INDEX].title = remoteControlEnabled ? "Stop remote control" : "Start remote control";
}

static void rcCloseSocket(int s)
{
    struct linger linger;
    linger.l_onoff = 1;
    linger.l_linger = 0;
    socSetsockopt(s, SOL_SOCKET, SO_LINGER, &linger, sizeof(struct linger));
    socClose(s);
}

static bool rcNetworkReady(void)
{
    bool registered = false;
    if(R_FAILED(srvIsServiceRegistered(&registered, "soc:U")) || !registered)
        return false;
    return Wifi__IsConnected();
}

static void rcThreadMain(void)
{
    if(rcBootMode)
    {
        Result res = -1;
        for(u32 i = 0; i < 60 && !rcShouldStop(); i++)
        {
            res = rcLoadConfig();
            if(R_SUCCEEDED(res) || res == RC_ERR_NO_PASSWORD)
                break;
            svcSleepThread(1000 * 1000 * 1000LL); // SD card may not be ready yet
        }
        if(R_FAILED(res) || !rcAutostart)
        {
            remoteControlEnabled = false;
            rcState = RC_OFF;
            return;
        }
        rcUpdateMenuTitle();
    }

    while(!rcShouldStop())
    {
        rcState = RC_WAITING;
        rcIp = 0;
        while(!rcShouldStop() && !rcNetworkReady())
            rcSleepUnlessStopped(2000);
        if(rcShouldStop())
            break;

        Result res = miniSocInit();
        if(R_FAILED(res))
        {
            rcLastError = res;
            rcState = RC_ERROR;
            rcSleepUnlessStopped(5000);
            continue;
        }

        int sock = socSocket(AF_INET, SOCK_STREAM, 0);
        if(sock < 0)
        {
            rcLastError = sock;
            rcState = RC_ERROR;
            miniSocExit();
            rcSleepUnlessStopped(5000);
            continue;
        }

        long hostId = socGethostid();
        if(hostId == 0 || hostId == -1)
        {
            rcCloseSocket(sock);
            miniSocExit();
            rcSleepUnlessStopped(2000);
            continue;
        }

        struct sockaddr_in saddr;
        memset(&saddr, 0, sizeof(saddr));
        saddr.sin_family = AF_INET;
        saddr.sin_port = htons(REMOTE_CONTROL_PORT);
        saddr.sin_addr.s_addr = (u32)hostId;

        res = socBind(sock, (struct sockaddr *)&saddr, sizeof(struct sockaddr_in));
        if(res == 0)
            res = socListen(sock, 1);
        if(res != 0)
        {
            rcLastError = res;
            rcState = RC_ERROR;
            rcCloseSocket(sock);
            miniSocExit();
            rcSleepUnlessStopped(5000);
            continue;
        }

        rcIp = saddr.sin_addr.s_addr;
        rcState = RC_LISTENING;

        u32 idleTicks = 0;
        while(!rcShouldStop())
        {
            struct pollfd pfd;
            pfd.fd = sock;
            pfd.events = POLLIN;
            pfd.revents = 0;

            int r = socPoll(&pfd, 1, 100);
            if(r < 0)
                break;
            if(r == 0)
            {
                // Every ~5s, make sure we're still on Wi-Fi with the same IP.
                if(++idleTicks >= 50)
                {
                    idleTicks = 0;
                    if(!Wifi__IsConnected() || (u32)socGethostid() != rcIp)
                        break;
                }
                continue;
            }
            if((pfd.revents & (POLLERR | POLLHUP | POLLNVAL)) || !(pfd.revents & POLLIN))
                break;

            struct sockaddr_in caddr;
            socklen_t clen = sizeof(caddr);
            int client = socAccept(sock, (struct sockaddr *)&caddr, &clen);
            if(client < 0)
            {
                if(client < -10000 || !Wifi__IsConnected() || (u32)socGethostid() != rcIp)
                    break;
                rcSleepUnlessStopped(100);
                continue;
            }

            idleTicks = 0;
            rcState = RC_CONNECTED;
            rcServeClient(client);
            InputRedirection_ResetRemoteState();
            rcCloseSocket(client);
            rcState = RC_LISTENING;
            if(!Wifi__IsConnected() || (u32)socGethostid() != rcIp)
                break;
        }

        rcCloseSocket(sock);
        miniSocExit();
    }

    rcState = RC_OFF;
    rcIp = 0;
}

static bool rcJoinThread(s64 timeout)
{
    if(!rcThreadCreated)
        return true;
    // MyThread_Join closes the handle even on timeout, so wait manually.
    if(svcWaitSynchronization(rcThread.handle, timeout) != 0)
        return false;
    svcCloseHandle(rcThread.handle);
    rcThread.handle = 0;
    rcThreadCreated = false;
    return true;
}

static Result rcCreateThread(bool bootMode)
{
    if(!rcJoinThread(5 * 1000 * 1000 * 1000LL))
        return (Result)0xE0000005; // previous instance still shutting down

    rcBootMode = bootMode;
    rcLastError = 0;
    remoteControlEnabled = true;
    Result res = MyThread_Create(&rcThread, rcThreadMain, rcThreadStack, sizeof(rcThreadStack), 53, CORE_SYSTEM);
    if(R_FAILED(res))
    {
        remoteControlEnabled = false;
        return res;
    }
    rcThreadCreated = true;
    return 0;
}

void RemoteControl_BootStart(void)
{
    rcCreateThread(true);
}

Result RemoteControl_Start(void)
{
    if(remoteControlEnabled)
        return 0;
    Result res = rcLoadConfig();
    if(R_FAILED(res))
        return res;
    res = rcCreateThread(false);
    rcUpdateMenuTitle();
    return res;
}

void RemoteControl_Stop(void)
{
    remoteControlEnabled = false;
    rcJoinThread(5 * 1000 * 1000 * 1000LL);
    rcUpdateMenuTitle();
}

/* ------------------------------------------------------------------ menu */

void RemoteControl_MenuToggle(void)
{
    bool wasEnabled = remoteControlEnabled;
    Result res = 0;

    if(wasEnabled)
        RemoteControl_Stop();
    else
        res = RemoteControl_Start();

    do
    {
        Draw_Lock();
        Draw_ClearFramebuffer();
        Draw_DrawString(10, 10, COLOR_TITLE, "Remote control");
        u32 posY = 30;

        if(wasEnabled)
            posY = Draw_DrawString(10, posY, COLOR_WHITE, "Remote control stopped.\n");
        else if(res == RC_ERR_NO_PASSWORD)
            posY = Draw_DrawString(10, posY, COLOR_WHITE, "No password set. Add a line\n\n  password=<at least 4 characters>\n\nto /luma/remote.cfg on the SD card.\n");
        else if(R_FAILED(res))
            posY = Draw_DrawFormattedString(10, posY, COLOR_WHITE, "Failed to start (0x%08lx).\n\nIs /luma/remote.cfg on the SD card?\n", (u32)res);
        else
        {
            u32 ip = rcIp;
            switch(rcState)
            {
                case RC_WAITING:
                    posY = Draw_DrawString(10, posY, COLOR_WHITE, "Waiting for Wi-Fi...\n");
                    break;
                case RC_LISTENING:
                    posY = Draw_DrawFormattedString(10, posY, COLOR_WHITE, "Listening on %lu.%lu.%lu.%lu:%d\n",
                        ip & 0xFF, (ip >> 8) & 0xFF, (ip >> 16) & 0xFF, ip >> 24, REMOTE_CONTROL_PORT);
                    break;
                case RC_CONNECTED:
                    posY = Draw_DrawString(10, posY, COLOR_WHITE, "Client connected.\n");
                    break;
                case RC_ERROR:
                    posY = Draw_DrawFormattedString(10, posY, COLOR_WHITE, "Network error (0x%08lx), retrying...\n", (u32)rcLastError);
                    break;
                default:
                    posY = Draw_DrawString(10, posY, COLOR_WHITE, "Starting...\n");
                    break;
            }
            posY = Draw_DrawString(10, posY + 10, COLOR_WHITE, "The console won't sleep while this is running.\n");
        }

        Draw_DrawString(10, posY + 20, COLOR_WHITE, "Press B to go back.");
        Draw_FlushFramebuffer();
        Draw_Unlock();
    }
    while(!(waitInputWithTimeout(1000) & KEY_B) && !menuShouldExit);
}
