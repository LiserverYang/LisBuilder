# Copyright 2025, LiserverYang. All rights reserved.

import subprocess
import os
import sys

from ..Logger import Logger
from ..LogLevelEnum import LogLevelEnum

LLVMLibs: str = ""
LLVMCommand: str = ""
LLVMIncludeCommand: str = ""

# Linker selection for the heavy (LLVM-bearing) links. Filled by
# InitLLVMConfig: "" means the system default (GNU ld), otherwise the flags
# that make the compiler driver use the lld shipped with --llvm-position.
LLVMLinkerFlags: str = ""


def _FindLld(LLVMPosition: str) -> str:
    """Path of the LLD GNU-style driver in this LLVM, or "" when absent.

    The GNU-style driver (ld.lld) is what g++ drives through -fuse-ld=lld --
    lld-link is the MSVC-style one and cannot link a MinGW g++ command line.

    Probing the LLVM we were pointed at matters: a bare -fuse-ld=lld is
    resolved by NAME through PATH, which on this machine finds a different
    LLVM install (C:/Program Files/LLVM) than --llvm-position (F:/LLVM).
    The caller pairs this with -B{LLVMPosition}/bin to pin the search.
    """
    Suffix: str = ".exe" if sys.platform == "win32" else ""
    for Name in ("ld.lld", "lld"):
        Candidate: str = os.path.join(LLVMPosition, "bin", Name + Suffix)
        if os.path.exists(Candidate):
            return Candidate
    return ""


def _ZstdLibArgument() -> str:
    """The zstd archive LLVM is linked against, as a PATH (or -lzstd).

    GNU ld resolves -lzstd to Build/Binaries/libzstd.lib, but lld does not
    search .lib files for -l at all (measured: "unable to find library
    -lzstd"). A plain path works for BOTH linkers, so the flag list carries
    the path and keeps one command line valid for either.
    """
    try:
        from ..BuildContext import BuildContext

        Root: str = getattr(BuildContext, "RootPath", "")
    except Exception:
        Root = ""
    if Root:
        Candidate: str = os.path.join(Root, "Build", "Binaries", "libzstd.lib")
        if os.path.exists(Candidate):
            return Candidate.replace("\\", "/")
    return "-lzstd"


def InitLLVMConfig(LLVMPosition: str, EnableLld: bool = True) -> None:
    """Probe llvm-config under ``LLVMPosition`` and populate the global
    LLVMLibs / LLVMCommand / LLVMIncludeCommand / LLVMLinkerFlags strings used
    by the Compiler and Main modules.

    ``LLVMPosition`` is the root of a local LLVM installation (e.g.
    ``F:/LLVM/``).  The function expects the following layout::

        {LLVMPosition}/bin/llvm-config(.exe)
        {LLVMPosition}/include/
        {LLVMPosition}/lib/

    ``EnableLld`` (default) links with the lld found next to llvm-config when
    it is there; ``--no-lld`` turns it off and the build uses GNU ld exactly
    as before. A missing lld is not an error -- the flag string just stays
    empty.
    """
    global LLVMLibs, LLVMCommand, LLVMIncludeCommand, LLVMLinkerFlags

    # Normalise trailing slashes so os.path.join produces clean paths.
    LLVMPosition = LLVMPosition.rstrip("/\\")

    LlvmConfigExe = os.path.join(LLVMPosition, "bin", "llvm-config")
    if sys.platform == "win32":
        LlvmConfigExe += ".exe"

    if not os.path.exists(LlvmConfigExe):
        Logger.Log(
            LogLevelEnum.Error,
            f"llvm-config not found at '{LlvmConfigExe}'. "
            f"Check --llvm-position (got '{LLVMPosition}').",
            True,
            -1,
        )

    try:
        Raw = subprocess.run(
            [LlvmConfigExe, "--system-libs", "--libnames", "--link-static", "all"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (FileNotFoundError, subprocess.CalledProcessError) as Exc:
        Logger.Log(
            LogLevelEnum.Error,
            f"llvm-config failed: {Exc}",
            True,
            -1,
        )

    # "libLLVMCore.lib libLLVMSupport.lib ... libxml2s.lib" ->
    # "-lLLVMCore -lLLVMSupport ..." (minus libxml2s which we don't ship).
    LLVMLibs = (
        " -l".join(
            lib.split(".")[0]
            for lib in Raw.replace(" libxml2s.lib", "").split()
        )
        + f" -lwinpthread -lmingwex -lmsvcr120 -lz {_ZstdLibArgument()}"
    )

    LLVMIncludeCommand = f"-I{LLVMPosition}/include"
    LLVMCommand = f"{LLVMIncludeCommand} -L{LLVMPosition}/lib/ -l{LLVMLibs}"

    # -B pins the search directory: g++ looks for ld.lld by NAME, and PATH may
    # hold a different LLVM than the one we compile against.
    Lld: str = _FindLld(LLVMPosition) if EnableLld else ""
    LLVMLinkerFlags = f"-B{LLVMPosition}/bin -fuse-ld=lld" if Lld else ""
    if LLVMLinkerFlags:
        Logger.Log(LogLevelEnum.Info, f"Linking with lld ({Lld}).")
