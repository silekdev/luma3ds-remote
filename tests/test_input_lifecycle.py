"""Compile the production lifecycle functions with deterministic OS stubs."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
def function(source, name):
    start = source.index("Result " + name + "(")
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]

class LifecycleTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc"), "requires host C compiler")
    def test_worker_exit_partial_patches_and_repeated_disable(self):
        source = (ROOT / "sysmodules/rosalina/source/input_redirection.c").read_text()
        body = function(source, "InputRedirection_Disable") + "\n" + function(source, "InputRedirection_SetPatches") + "\n" + function(source, "InputRedirection_ConfigurePatches")
        harness = r"""
#include <stdbool.h>
#include <assert.h>
typedef int Result;
typedef int Handle;
typedef long long s64;
#define R_FAILED(x) ((x)<0)
#define R_SUCCEEDED(x) ((x)>=0)
#define GET_VERSION_MINOR(x) (x)
static bool inputRedirectionEnabled, hidPatched, irPatched;
typedef int LightLock;
static LightLock patchConfigLock;
static int lockDepth;
static void LightLock_Lock(LightLock *l) { (void)l; assert(lockDepth==0); lockDepth++; }
static void LightLock_Unlock(LightLock *l) { (void)l; assert(lockDepth==1); lockDepth--; }
static struct { int handle; } inputRedirectionThread;
static int inputRedirectionThreadStartedEvent;
static int clears, hidCalls, irCalls, toggles, joinResult, irResult;
void InputRedirection_ResetRemoteState(void) { clears++; }
int MyThread_Join(void *p, s64 t) { (void)p;(void)t; if(!joinResult)inputRedirectionThread.handle=0; return joinResult; }
int svcCloseHandle(int h) { (void)h; return 0; }
int osGetKernelVersion(void) { return 50; }
int svcKernelSetState(int t, int v) { (void)t;(void)v; toggles++; return 0; }
int OpenProcessByName(char *n, int *h) { (void)n;*h=1;return 0; }
int InputRedirection_DoUndoHidPatches(int h,bool on) { (void)h;(void)on;hidCalls++;return 0; }
int InputRedirection_DoUndoIrPatches(int h,bool on) { (void)h;(void)on;irCalls++;return irResult; }
Result InputRedirection_SetPatches(bool enabled);
Result InputRedirection_ConfigurePatches(bool enabled, bool requestIr);
"""
        checks = r"""
int main(void) {
    // Network worker is already off, but both patches remain installed.
    inputRedirectionEnabled=false;hidPatched=irPatched=true;
    inputRedirectionThread.handle=9;
    assert(InputRedirection_Disable(100)==0);
    assert(!hidPatched && !irPatched && clears==1);
    assert(hidCalls==1 && irCalls==1 && toggles==2);
    assert(InputRedirection_Disable(100)==0);
    assert(hidCalls==1 && irCalls==1 && toggles==2);
    assert(InputRedirection_SetPatches(true)==0);
    assert(InputRedirection_SetPatches(true)==0);
    assert(hidCalls==2 && irCalls==2);
    // Partial failure retains truthful state so another disable can retry.
    irResult=-1;
    assert(InputRedirection_Disable(100)==-1);
    assert(!hidPatched && irPatched);
    irResult=0;
    assert(InputRedirection_Disable(100)==0);
    assert(!hidPatched && !irPatched);
    // A cold ordinary session must never touch IR, even during teardown.
    hidCalls=irCalls=0;
    assert(InputRedirection_ConfigurePatches(true,false)==0);
    assert(hidPatched && !irPatched && irCalls==0);
    assert(InputRedirection_Disable(100)==0);
    assert(!hidPatched && !irPatched && irCalls==0 && hidCalls==2);
    // An explicit IR command upgrades the active session once.
    assert(InputRedirection_ConfigurePatches(true,false)==0);
    irResult=-1;
    assert(InputRedirection_ConfigurePatches(true,true)==-1);
    assert(hidPatched && !irPatched);
    irResult=0;
    assert(InputRedirection_ConfigurePatches(true,true)==0);
    assert(InputRedirection_ConfigurePatches(true,false)==0);
    assert(hidPatched && irPatched && irCalls==2 && hidCalls==3);
    assert(InputRedirection_Disable(100)==0);
    assert(!hidPatched && !irPatched && irCalls==3 && hidCalls==4);
    // A worker still running at timeout must not be silently forgotten.
    inputRedirectionThread.handle=9;joinResult=-2;
    assert(InputRedirection_Disable(100)==-2);
    assert(inputRedirectionThread.handle==9);
    assert(lockDepth==0);
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            exe=Path(tmp)/"test"
            subprocess.run(["cc","-Wall","-Wextra","-Werror","-x","c","-","-o",exe],
                           input=(harness+body+checks).encode(),check=True)
            subprocess.run([exe],check=True)
