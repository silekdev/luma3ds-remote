"""Compile production remote-control network lifecycle functions with deterministic stubs."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def extract_function(source: str, signature_prefix: str) -> str:
    start = source.index(signature_prefix)
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


class RemoteNetworkLifecycleTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "requires host C compiler")
    def test_router_restart_poll_errors_and_reconnect(self):
        rc_source = (ROOT / "sysmodules/rosalina/source/remote_control.c").read_text()
        body = "\n\n".join(
            [
                extract_function(rc_source, "static void rcSleepUnlessStopped("),
                extract_function(rc_source, "static int rcWaitReadable("),
                extract_function(rc_source, "static int rcWaitWritable("),
                extract_function(rc_source, "static bool rcSendAll("),
                extract_function(rc_source, "static void rcCloseSocket("),
                extract_function(rc_source, "static bool rcNetworkReady("),
                extract_function(rc_source, "static void rcThreadMain("),
            ]
        )

        harness = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef int32_t s32;
typedef int64_t s64;
typedef uint64_t u64;
typedef int32_t Result;
typedef uint32_t socklen_t;
typedef uint32_t nfds_t;

#define R_SUCCEEDED(res) ((res) >= 0)
#define R_FAILED(res)    ((res) < 0)

#define AF_INET 2
#define SOCK_STREAM 1
#define SOL_SOCKET 0xFFFF
#define SO_LINGER 0x0080

#define POLLIN   0x0001
#define POLLOUT  0x0004
#define POLLERR  0x0008
#define POLLHUP  0x0010
#define POLLNVAL 0x0020

#define REMOTE_CONTROL_PORT 4955
#define RC_ERR_NO_PASSWORD ((Result)0xE0000001)

enum { RC_OFF = 0, RC_WAITING, RC_LISTENING, RC_CONNECTED, RC_ERROR };

struct pollfd {
    int fd;
    short events;
    short revents;
};

struct linger {
    int l_onoff;
    int l_linger;
};

struct in_addr {
    u32 s_addr;
};

struct sockaddr {
    u16 sa_family;
    char sa_data[14];
};

struct sockaddr_in {
    u16 sin_family;
    u16 sin_port;
    struct in_addr sin_addr;
    char sin_zero[8];
};

static u16 htons(u16 x) { return (u16)((x << 8) | (x >> 8)); }

static bool remoteControlEnabled = true;
static bool preTerminationRequested = false;
static bool rcBootMode = false;
static bool rcAutostart = false;
static volatile u32 rcState = RC_OFF;
static volatile Result rcLastError = 0;
static volatile u32 rcIp = 0;

static inline bool rcShouldStop(void) {
    return !remoteControlEnabled || preTerminationRequested;
}

static Result rcLoadConfig(void) { return 0; }
static void rcUpdateMenuTitle(void) {}
static void InputRedirection_ResetRemoteState(void) {}
static void rcServeClient(int fd) { (void)fd; }

/* Test state */
static int scenario = 0;
static int pollCalls = 0;
static int acceptCalls = 0;
static int sendCalls = 0;
static int closeCalls = 0;
static int initCalls = 0;
static int exitCalls = 0;
static int bindCalls = 0;
static int sleepCalls = 0;
static bool wifiConnected = true;
static long hostId = 0x0101A8C0; /* 192.168.1.1 */
static int nextSockFd = 10;

static Result srvIsServiceRegistered(bool *out, const char *name) {
    (void)name;
    *out = true;
    return 0;
}

static void svcSleepThread(s64 ns) {
    (void)ns;
    sleepCalls++;
}

static bool Wifi__IsConnected(void) {
    return wifiConnected;
}

static Result miniSocInit(void) {
    initCalls++;
    return 0;
}

static Result miniSocExit(void) {
    exitCalls++;
    return 0;
}

static int socSocket(int domain, int type, int protocol) {
    (void)domain; (void)type; (void)protocol;
    return nextSockFd++;
}

static int socBind(int sockfd, const struct sockaddr *addr, socklen_t addrlen) {
    (void)sockfd; (void)addr; (void)addrlen;
    bindCalls++;
    return 0;
}

static int socListen(int sockfd, int backlog) {
    (void)sockfd; (void)backlog;
    return 0;
}

static int socSetsockopt(int s, int level, int optname, const void *optval, socklen_t optlen) {
    (void)s; (void)level; (void)optname; (void)optval; (void)optlen;
    return 0;
}

static int socClose(int s) {
    (void)s;
    closeCalls++;
    return 0;
}

static long socGethostid(void) {
    if (scenario == 3) {
        /* First call right after Wi-Fi returns has no DHCP IP yet; second has valid IP. */
        if (initCalls == 1) return 0;
        return 0x0201A8C0;
    }
    return hostId;
}

static int socPoll(struct pollfd *fds, nfds_t nfds, int timeout) {
    (void)nfds; (void)timeout;
    pollCalls++;
    if (pollCalls > 200) {
        /* Guard against infinite spin loop! */
        remoteControlEnabled = false;
        return 0;
    }

    if (scenario == 1) {
        /* Router restarted: socket gets POLLERR/POLLHUP on first poll.
           On second socket (after reconnect), stop cleanly. */
        if (initCalls == 1) {
            fds[0].revents = POLLERR | POLLHUP;
            return 1;
        }
        remoteControlEnabled = false;
        return 0;
    }

    if (scenario == 2) {
        /* Router restarted: socPoll returns -1 (socket error, not < -10000) while Wi-Fi is back. */
        if (initCalls == 1) {
            return -1;
        }
        remoteControlEnabled = false;
        return 0;
    }

    if (scenario == 3) {
        /* Valid IP bound on second init -> stop cleanly. */
        remoteControlEnabled = false;
        return 0;
    }

    if (scenario == 4) {
        /* rcWaitReadable: Wi-Fi drops silently while client is idle. */
        if (pollCalls >= 5)
            wifiConnected = false;
        return 0;
    }

    if (scenario == 5) {
        /* rcSendAll: socket never becomes writable and Wi-Fi drops. */
        if (pollCalls >= 5)
            wifiConnected = false;
        return 0;
    }

    return 0;
}

static int socAccept(int sockfd, struct sockaddr *addr, socklen_t *addrlen) {
    (void)sockfd; (void)addr; (void)addrlen;
    acceptCalls++;
    return -1;
}

static int socSend(int sockfd, const void *buf, size_t len, int flags) {
    (void)sockfd; (void)buf; (void)flags;
    sendCalls++;
    return (int)len;
}
"""

        checks = r"""
static void reset_state(int sc) {
    scenario = sc;
    pollCalls = acceptCalls = sendCalls = closeCalls = initCalls = exitCalls = bindCalls = sleepCalls = 0;
    wifiConnected = true;
    hostId = 0x0101A8C0;
    remoteControlEnabled = true;
    preTerminationRequested = false;
    rcBootMode = false;
    rcState = RC_OFF;
    rcIp = 0;
}

int main(void) {
    /* Scenario 1: POLLERR|POLLHUP on listening socket must NOT spin on socAccept(-1),
       must tear down and re-init cleanly. */
    reset_state(1);
    rcThreadMain();
    assert(initCalls == 2);
    assert(exitCalls == 2);
    assert(acceptCalls == 0);
    assert(pollCalls < 10);

    /* Scenario 2: socPoll returning -1 (socket error > -10000) must break and re-init,
       not spin forever while wifiConnected is true. */
    reset_state(2);
    rcThreadMain();
    assert(initCalls == 2);
    assert(exitCalls == 2);
    assert(pollCalls < 10);

    /* Scenario 3: socGethostid() == 0 right after Wi-Fi comes back must not bind 0.0.0.0. */
    reset_state(3);
    rcThreadMain();
    assert(initCalls == 2);
    assert(bindCalls == 1);
    assert(rcIp == 0); /* cleared on exit */

    /* Scenario 4: rcWaitReadable must bail out promptly when Wi-Fi drops, not wait 10 minutes. */
    reset_state(4);
    int wr = rcWaitReadable(10, 10 * 60 * 1000);
    assert(wr == -1);
    assert(pollCalls < 100);

    /* Scenario 5: rcSendAll must bail out promptly when send buffer stalls and Wi-Fi drops. */
    reset_state(5);
    assert(!rcSendAll(10, "hello", 5));
    assert(sendCalls == 0);
    assert(pollCalls < 100);

    return 0;
}
"""

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "rc_net_test"
            subprocess.run(
                ["cc", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", exe],
                input=(harness + body + checks).encode(),
                check=True,
            )
            subprocess.run([exe], check=True)

    @unittest.skipUnless(shutil.which("cc"), "requires host C compiler")
    def test_minisoc_exit_cleans_state_even_if_shutdown_fails(self):
        minisoc_source = (ROOT / "sysmodules/rosalina/source/minisoc.c").read_text()
        body = "\n\n".join(
            [
                extract_function(minisoc_source, "void miniSocLockState("),
                extract_function(minisoc_source, "void miniSocUnlockState("),
                extract_function(minisoc_source, "Result miniSocExitDirect("),
            ]
        )

        harness = r"""
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>

typedef uint32_t u32;
typedef int32_t s32;
typedef int32_t Result;
typedef u32 Handle;

#define R_SUCCEEDED(res) ((res) >= 0)
#define R_FAILED(res)    ((res) < 0)
#define MEMOP_FREE 1
#define MEMPERM_DONTCARE 0
#define NDM_EXCLUSIVE_STATE_INFRASTRUCTURE 1

static void __dmb(void) {}

static u32 socContextAddr = 0x08000000;
static u32 socContextSize = 0x60000;
static Handle miniSocHandle = 42;
static Handle miniSocMemHandle = 43;
static bool exclusiveStateEntered = true;
static bool miniSocEnabled = true;

static int ndmuRefCount = 1;
static int kernelToggles = 0;
static Result shutdownResult = -1;
static Result unlockResult = -1;

static bool isServiceUsable(const char *name) { (void)name; return true; }
static Result ndmuInit(void) { ndmuRefCount++; return 0; }
static void ndmuExit(void) { ndmuRefCount--; }
static Result NDMU_EnterExclusiveState(int s) { (void)s; return 0; }
static Result NDMU_LeaveExclusiveState(void) { return 0; }
static Result NDMU_LockState(void) { return 0; }
static Result NDMU_UnlockState(void) { return unlockResult; }
static Result SOCU_Shutdown(void) { return shutdownResult; }
static Result svcCloseHandle(Handle h) { (void)h; return 0; }
static Result svcControlMemory(u32 *out, u32 a0, u32 a1, u32 sz, int op, int perm) {
    (void)out; (void)a0; (void)a1; (void)sz; (void)op; (void)perm;
    return 0;
}
static Result svcKernelSetState(u32 t, u32 v) {
    (void)t; (void)v;
    kernelToggles++;
    return 0;
}
"""

        checks = r"""
int main(void) {
    /* Even when SOCU_Shutdown() and NDMU_UnlockState() fail during a network drop,
       miniSocExitDirect must still release NDM state, clear miniSocEnabled, and toggle kernel state. */
    Result ret = miniSocExitDirect();
    assert(ret == -1);
    assert(!miniSocEnabled);
    assert(!exclusiveStateEntered);
    assert(ndmuRefCount == 0);
    assert(kernelToggles == 1);
    return 0;
}
"""

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "minisoc_test"
            subprocess.run(
                ["cc", "-Wall", "-Wextra", "-Werror", "-x", "c", "-", "-o", exe],
                input=(harness + body + checks).encode(),
                check=True,
            )
            subprocess.run([exe], check=True)
