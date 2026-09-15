# Copyright 2025, LiserverYang. All rights reserved.

from .Logger import Logger
from .LogLevelEnum import LogLevelEnum
from .BuildContext import BuildContext
from .SystemEnum import SystemEnum
from .Config import LLVMConfig
from .Functions import RunLinkCommand
from typing import List, Tuple

import concurrent.futures
import glob
import os
import shutil
import subprocess
import sys
import threading

# A single "bottom line" that is overwritten every time a new test source starts
# compiling, the way ninja / cmake show progress. Writes go through a lock
# because the compile pool is multi-threaded.
_StatusLock = threading.Lock()
_StatusLastLen: int = 0


def _PrintStatus(Text: str) -> None:
    global _StatusLastLen
    with _StatusLock:
        Padding = max(0, _StatusLastLen - len(Text))
        sys.stdout.write("\r" + Text + (" " * Padding))
        sys.stdout.flush()
        _StatusLastLen = len(Text)


def _ClearStatus() -> None:
    global _StatusLastLen
    with _StatusLock:
        if _StatusLastLen > 0:
            sys.stdout.write("\r" + (" " * _StatusLastLen) + "\r")
            sys.stdout.flush()
            _StatusLastLen = 0


def GetTestExePath() -> str:
    """Path of the shared gtest binary (root-anchored, platform suffix).

    BuildModule uses this for the skip-path "do tests need re-running" check,
    so the path logic lives in exactly one place.
    """
    RootPath: str = getattr(BuildContext, "RootPath", "")
    Base: str = (
        os.path.join(RootPath, "Build", "Intermediate", "test")
        if RootPath
        else "./Build/Intermediate/test"
    )
    return Base + (".exe" if BuildContext.SystemType == SystemEnum.Windows else "")


def _TestObjectPath(ModuleName: str, Source: str) -> str:
    """Per-source object for a test TU.

    The test binary used to be built by ONE g++ invocation that compiled every
    Tests/*.cpp sequentially (and recompiled all of them on every test run).
    Giving each TU its own object lets them compile in PARALLEL and lets an
    unchanged TU be reused.
    """
    RootPath: str = getattr(BuildContext, "RootPath", "")
    Base: str = os.path.join(
        RootPath if RootPath else ".", "Build", "Intermediate", "Tests", ModuleName
    )
    os.makedirs(Base, exist_ok=True)
    return os.path.join(Base, os.path.basename(Source) + ".o")


def _CompileTestTU(Source: str, Object: str, Flags: str) -> Tuple[bool, str, str]:
    _PrintStatus(f"Compiling test {Source}")
    Result = subprocess.run(
        f"g++ {Source} -o {Object} -c {Flags}",
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="UTF-8",
    )
    return (Result.returncode == 0, Source, Result.stderr)


def _TestShardCount() -> int:
    """How many test processes to run in parallel.

    The suite is CPU-bound (every runtime test compiles Lis source in-process),
    so it shards across the same thread budget the compiles use. The
    LIS_TEST_SHARDS environment variable overrides it (1 = the old
    single-process behaviour, which is what to use when debugging).
    """
    Override = os.environ.get("LIS_TEST_SHARDS", "").strip()
    if Override.isdigit() and int(Override) > 0:
        return int(Override)
    Threads = int(getattr(BuildContext.Arguments, "threads", 1) or 1)
    # PHYSICAL cores, not the logical ones: the shards are memory-heavy (LLVM
    # codegen in-process), and oversubscribing SMT threads measurably slows the
    # suite down (16 shards on this 8c/16t box ran 36 s against 20 s at 8).
    # os.cpu_count() reports the logical count, hence the halving.
    Logical = os.cpu_count() or 2
    Physical = max(1, Logical // 2)
    return max(1, min(Threads, Physical, 16))


def TestModule(
    ModuleName: str,
    ModulePath: str,
    ModuleOFiles: List[str],
    ArgumentsAdded: str,
    CxxStanderd: str,
):
    """
    This function can test a module with google test.

    The g++ flags must match the module's own compile flags: the module objects
    are built with -std={CxxStanderd} and (for the Compiler module) link against
    LLVM. Rebuilding the test TUs under the default standard would change the
    layout of internal-linkage statics in headers (e.g. Token.hpp's
    keywords/keywordsMap), crashing during static init.
    """

    Logger.Log(LogLevelEnum.Info, f"Testing module '{ModuleName}'")

    TestPath: str = ModulePath + "/Tests/"
    ExePosition = GetTestExePath()

    Sources: List[str] = sorted(glob.glob(TestPath + "*.cpp"))
    if not Sources:
        return

    # The test TUs include the module's headers, so any module rebuild (which is
    # exactly when tests re-run) invalidates them: key their freshness off the
    # module objects as well as their own source.
    NewestModuleInput: float = 0.0
    for Obj in ModuleOFiles:
        if os.path.exists(Obj):
            NewestModuleInput = max(NewestModuleInput, os.path.getmtime(Obj))

    # A shared test header (RuntimeTestFixture.hpp) is an input of EVERY test
    # TU, so it invalidates all of them — the per-source mtime alone would miss
    # a header-only change.
    for Header in glob.glob(TestPath + "*.hpp"):
        NewestModuleInput = max(NewestModuleInput, os.path.getmtime(Header))

    CompileFlags: str = (
        f"-std={CxxStanderd} {ArgumentsAdded} -I{ModulePath}/Public/ "
        f"{LLVMConfig.LLVMIncludeCommand}"
    )

    Jobs: List[Tuple[str, str]] = []
    for Source in Sources:
        Object = _TestObjectPath(ModuleName, Source)
        if (
            not os.path.exists(Object)
            or os.path.getmtime(Object) < os.path.getmtime(Source)
            or os.path.getmtime(Object) < NewestModuleInput
        ):
            Jobs.append((Source, Object))

    if Jobs:
        Failed: List[str] = []
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, int(getattr(BuildContext.Arguments, "threads", 1) or 1))
        ) as Executor:
            Futures = {
                Executor.submit(_CompileTestTU, Source, Object, CompileFlags): Source
                for (Source, Object) in Jobs
            }
            for Future in concurrent.futures.as_completed(Futures):
                Ok, Source, Error = Future.result()
                if not Ok:
                    Failed.append(Source)
                    _ClearStatus()
                    print(Error)
        _ClearStatus()
        if Failed:
            Logger.Log(
                LogLevelEnum.Error,
                f"Unable to build test file(s) for module '{ModuleName}': "
                f"{', '.join(os.path.basename(F) for F in Failed)}",
                True,
                -1,
            )

    TestObjects: List[str] = [_TestObjectPath(ModuleName, S) for S in Sources]

    BuildResult = RunLinkCommand(
        f"g++ -std={CxxStanderd} {' '.join(TestObjects)} {' '.join(ModuleOFiles)} "
        f"-o {ExePosition} {ArgumentsAdded} -I{ModulePath}/Public/ "
        f"{LLVMConfig.LLVMCommand}",
        LLVMConfig.LLVMLinkerFlags,
    )

    if BuildResult != 0:
        Logger.Log(
            LogLevelEnum.Error,
            f"Unable to build test file for module '{ModuleName}' "
            f"and the compiler return {BuildResult}",
            True,
            -1,
        )

    # The test binary links the MinGW runtime (libstdc++-6.dll & friends) found
    # next to g++. That directory is not necessarily on the inherited PATH, so
    # prepend it or Windows aborts the process with STATUS_ENTRYPOINT_NOT_FOUND
    # (0xC0000139).
    RunEnv = dict(os.environ)
    GxxDir = os.path.dirname(shutil.which("g++") or "")
    if GxxDir and RunEnv.get("PATH", ""):
        RunEnv["PATH"] = GxxDir + os.pathsep + RunEnv["PATH"]

    Shards = _TestShardCount()
    if Shards <= 1:
        if subprocess.run([ExePosition], env=RunEnv).returncode != 0:
            Logger.Log(
                LogLevelEnum.Error,
                f"Test module '{ModuleName}' failed. See the log to find out what happened.",
                True,
                -1,
            )
        return

    # Sharded run: gtest splits the suite across processes by test index, so N
    # processes use N cores. Their output is buffered and printed per shard
    # (interleaving it would be unreadable) and ANY failing shard fails the
    # build, exactly like the single-process run did.
    Logger.Log(LogLevelEnum.Info, f"Running tests in {Shards} shards")

    def RunShard(Index: int) -> Tuple[int, str]:
        Env = dict(RunEnv)
        Env["GTEST_TOTAL_SHARDS"] = str(Shards)
        Env["GTEST_SHARD_INDEX"] = str(Index)
        Result = subprocess.run(
            [ExePosition],
            env=Env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="UTF-8",
            errors="replace",
        )
        return (Result.returncode, Result.stdout or "")

    Outputs: List[Tuple[int, int, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=Shards) as Executor:
        Futures = {Executor.submit(RunShard, I): I for I in range(Shards)}
        for Future in concurrent.futures.as_completed(Futures):
            Index = Futures[Future]
            Code, Text = Future.result()
            Outputs.append((Index, Code, Text))

    Outputs.sort(key=lambda Item: Item[0])

    FailedShards = [Item for Item in Outputs if Item[1] != 0]
    for Index, Code, Text in Outputs:
        if Code != 0 or os.environ.get("LIS_TEST_VERBOSE", "").strip() == "1":
            Marker = "FAILED" if Code != 0 else "ok"
            print(f"----- test shard {Index} ({Marker}, exit {Code}) -----")
            print(Text)

    if FailedShards:
        Logger.Log(
            LogLevelEnum.Error,
            f"Test module '{ModuleName}' failed in {len(FailedShards)} of {Shards} "
            f"shard(s). See the log to find out what happened.",
            True,
            -1,
        )
