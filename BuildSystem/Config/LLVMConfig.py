# Copyright 2025, LiserverYang. All rights reserved.

import glob
import subprocess
import os
import sys
from typing import List, Tuple

from ..Logger import Logger
from ..LogLevelEnum import LogLevelEnum

# The linker flags for LLVM. Every token is a complete flag (-lLLVMCore) or a
# library path, so a command line is built by plain concatenation -- the old
# contract ("prepend -l to LLVMLibs") is what broke the GNU-style installs,
# where llvm-config already reports the "lib" prefix itself.
LLVMLibs: str = ""
LLVMCommand: str = ""
LLVMIncludeCommand: str = ""

# Linker selection for the heavy (LLVM-bearing) links. Filled by
# InitLLVMConfig: "" means the system default (GNU ld), otherwise the flags
# that make the compiler driver use the lld shipped with --llvm-position.
LLVMLinkerFlags: str = ""


def _IsWindows() -> bool:
    """Whether this build runs on Windows.

    sys.platform and not BuildContext.SystemType: Functions imports this
    module, so asking it back would be an import cycle.
    """
    return sys.platform == "win32"


def _FindLld(LLVMPosition: str) -> str:
    """Path of the LLD GNU-style driver in this LLVM, or "" when absent.

    The GNU-style driver (ld.lld) is what g++ drives through -fuse-ld=lld --
    lld-link is the MSVC-style one and cannot link a MinGW g++ command line.

    Probing the LLVM we were pointed at matters: a bare -fuse-ld=lld is
    resolved by NAME through PATH, which on this machine finds a different
    LLVM install (C:/Program Files/LLVM) than --llvm-position (F:/LLVM).
    The caller pairs this with -B{LLVMPosition}/bin to pin the search.
    """
    Suffix: str = ".exe" if _IsWindows() else ""
    for Name in ("ld.lld", "lld"):
        Candidate: str = os.path.join(LLVMPosition, "bin", Name + Suffix)
        if os.path.exists(Candidate):
            return Candidate
    return ""


def _ZstdLibArgument() -> str:
    """The zstd archive LLVM is linked against, as a PATH (or -lzstd).

    Windows only. The LLVM there is an MSVC build whose zstd is the
    libzstd.lib shipped next to the build system: GNU ld resolves -lzstd to
    it, but lld does not search .lib files for -l at all (measured: "unable
    to find library -lzstd"). A plain path works for BOTH linkers, so the
    flag list carries the path and keeps one command line valid for either.
    Linux/macOS need none of this -- zstd is an ordinary system library that
    llvm-config already reports through --system-libs.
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


def _RunLLVMConfig(LLVMConfigExe: str, Arguments: List[str], bFatal: bool = True) -> str:
    """Run one llvm-config query and return its stdout.

    Every answer is taken from llvm-config instead of being guessed per
    platform: only it knows how this particular LLVM was configured (library
    names, system libraries, library directory).

    :param bFatal: exit the build when the query fails (the default). A
        non-fatal query returns "" and lets the caller fall back.
    """

    try:
        return subprocess.run(
            [LLVMConfigExe] + Arguments,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (FileNotFoundError, subprocess.CalledProcessError) as Exc:
        if not bFatal:
            return ""
        Logger.Log(
            LogLevelEnum.Error,
            f"llvm-config {' '.join(Arguments)} failed: {Exc}",
            True,
            -1,
        )

    return ""


def _LibraryDir(LlvmConfigExe: str, LLVMPosition: str) -> str:
    """Where this LLVM keeps its archives (the '-L' directory), no trailing '/'.

    llvm-config is asked instead of assuming {LLVMPosition}/lib: a distro may
    put the libraries somewhere else, and the answer must also be the
    directory the component archives were checked in. Windows llvm-config
    reports backslashes, which become the slashes the rest of the command
    lines already use.
    """

    Reported: str = _RunLLVMConfig(LlvmConfigExe, ["--libdir"], bFatal=False)
    Directory: str = Reported.strip().replace("\\", "/").rstrip("/")
    return Directory if Directory else f"{LLVMPosition}/lib"


def _LibraryFlag(Token: str) -> str:
    """Turn one llvm-config library token into a linker flag.

    llvm-config names libraries the way its LLVM was built, and BOTH naming
    conventions reach this build system:

        MSVC build    LLVMCore.lib   psapi.lib      (Windows, MinGW g++)
        GNU build     libLLVMCore.a  libzstd.so.1   (Linux, macOS)

    "-l" puts the "lib" prefix back, so the two need opposite treatment. The
    old code stripped only the extension and prefixed "-l" itself, which
    produced "-llibLLVMCore" for a GNU install (the file is libLLVMCore.a,
    so ld searched for liblibLLVMCore.a) and "-l-lrt" for the system
    libraries llvm-config already prints as flags.
    """

    # Ready-made flags (-lfoo) and paths (C:/LLVM/lib/LLVMCore.lib) are usable
    # exactly as they are.
    if Token.startswith("-") or "/" in Token or "\\" in Token:
        return Token

    Name: str = Token
    for Marker in (".so", ".dylib", ".a", ".lib"):
        Index: int = Name.find(Marker)
        if Index == -1:
            continue
        Name = Name[:Index]
        if Marker == ".lib":
            # MSVC naming: the "lib" of libxml2s.lib is part of the NAME, and
            # MinGW's ld finds NAME.lib through -L, so it must survive.
            return "-l" + Name
        break
    else:
        return Token

    # GNU naming: -l re-adds the prefix, and the version suffix of a shared
    # object (libLLVM.so.20.1) is not part of the link name.
    if Name.startswith("lib"):
        Name = Name[len("lib") :]
    return "-l" + Name


def _ComponentFlags(Tokens: List[str], LibraryDir: str) -> Tuple[List[str], List[str]]:
    """LLVM component flags, and the ones whose archive is not installed.

    Distro builds split optional components into their own package: Ubuntu's
    llvm-20-dev installs every libLLVM*.a but NOT libPolly.a (that is
    libpolly-20-dev), while "llvm-config --libnames all" still lists Polly.
    Keeping such a name in the command line turns the whole link into
    "cannot find -lPolly", so a component whose archive is missing from the
    library directory is left out and reported -- otherwise the linker blames
    an undefined symbol on the caller instead of on the missing package.
    """

    Kept: List[str] = []
    Missing: List[str] = []

    for Token in Tokens:
        if (
            Token.startswith("-")
            or "/" in Token
            or "\\" in Token
            or os.path.exists(os.path.join(LibraryDir, Token))
        ):
            Kept.append(_LibraryFlag(Token))
        else:
            Missing.append(_LibraryFlag(Token))

    return Kept, Missing


def _CompilerKnowsLibrary(Name: str) -> bool:
    """Whether g++ can resolve -l<Name> on this machine.

    -print-file-name echoes its argument back when the file is nowhere in the
    compiler's search path, which is exactly the "cannot find -lNAME" a link
    would fail with -- but without paying for a failed link, and through the
    same compiler driver that will do the linking.
    """

    try:
        for Suffix in (".so", ".dylib", ".a"):
            Wanted: str = f"lib{Name}{Suffix}"
            Output: str = subprocess.run(
                ["g++", f"-print-file-name={Wanted}"],
                capture_output=True,
                text=True,
            ).stdout.strip()
            if Output and Output != Wanted:
                return True
    except OSError:
        # No driver to ask: assume it is there and let the linker decide.
        return True

    return False


def _CompilerLibraryDirs() -> List[str]:
    """Directories the compiler makes the linker search for -l libraries.

    "-print-search-dirs" prints them colon-separated behind "libraries:",
    prefixed by an '='. The entries are the ones g++ itself passes on with -L,
    so a file found here is a file a link can reach.
    """

    try:
        Output: str = subprocess.run(
            ["g++", "-print-search-dirs"],
            capture_output=True,
            text=True,
        ).stdout
    except OSError:
        return []

    Dirs: List[str] = []
    for Line in Output.splitlines():
        if not Line.startswith("libraries:"):
            continue
        for Entry in Line[len("libraries:") :].lstrip(" =").split(":"):
            if Entry:
                Dirs.append(Entry)
    return Dirs


def _RuntimeLibraryFlag(Name: str) -> str:
    """'-l:libNAME.so.N' for a runtime library that is installed, or "".

    Distributions split a library in two packages: the runtime one installs
    libzstd.so.1, and only the -dev package adds the libzstd.so symlink that
    -lzstd resolves. LLVM's Support archive calls into zlib/zstd itself (it
    compresses debug sections), so a static LLVM link needs them even when
    the program never asks for them -- measured on Ubuntu: libLLVMSupport.a
    leaves compressBound/ZSTD_createCCtx undefined without them.

    GNU ld accepts the runtime file as it is through '-l:EXACT-NAME', the
    very form its own "cannot find" note suggests, and the SONAME inside it
    still drives the runtime lookup, so the binary resolves the library the
    normal way. The version suffix is searched for rather than guessed --
    trying "1", then "2", then ... is what this avoids.
    """

    for Directory in _CompilerLibraryDirs():
        Candidates: List[str] = sorted(
            glob.glob(os.path.join(Directory, f"lib{Name}.so.*"))
        )
        if Candidates:
            return "-l:" + os.path.basename(Candidates[0])
    return ""


def _SystemFlags(
    Tokens: List[str],
) -> Tuple[List[str], List[str], List[str]]:
    """Flags for the non-LLVM libraries LLVM itself links (zlib, zstd, ...).

    On Windows these are MSVC names (psapi.lib) that only need the -l prefix.
    libxml2s.lib is dropped on purpose: LLVM's MSVC build links libxml2 there,
    we do not ship it, and the components this build uses do not need it.

    On the GNU side llvm-config already prints flags, but a STATIC link also
    needs the matching library present: -lzstd without any zstd is one more
    "cannot find -lzstd" that has nothing to do with LLVM's own flags. Such a
    name is first retried as the installed runtime library, and only when
    even that is absent is it left out and reported -- a machine carrying
    neither can still link as long as no LLVM object references the symbols.

    :returns: ``(kept, bridged, missing)`` -- the flags to use, the ones that
        came from a runtime library instead of a development one (reported,
        because the result links that library at run time), and the ones that
        are nowhere to be found.
    """

    Kept: List[str] = []
    Bridged: List[str] = []
    Missing: List[str] = []

    for Token in Tokens:
        if Token.endswith(".lib"):
            if Token != "libxml2s.lib":
                Kept.append(_LibraryFlag(Token))
            continue

        Flag: str = _LibraryFlag(Token)
        if not Flag.startswith("-l"):
            # An unusual flag or a path: nothing to verify, keep it as is.
            Kept.append(Flag)
            continue

        if _IsWindows() or _CompilerKnowsLibrary(Flag[len("-l") :]):
            Kept.append(Flag)
            continue

        Runtime: str = _RuntimeLibraryFlag(Flag[len("-l") :])
        if Runtime:
            Kept.append(Runtime)
            Bridged.append(f"{Flag} -> {Runtime}")
        else:
            Missing.append(Flag)

    return Kept, Bridged, Missing


def InitLLVMConfig(LLVMPosition: str, EnableLld: bool = True) -> None:
    """Probe llvm-config under ``LLVMPosition`` and populate the global
    LLVMLibs / LLVMCommand / LLVMIncludeCommand / LLVMLinkerFlags strings used
    by the Compiler and Main modules.

    ``LLVMPosition`` is the root of a local LLVM installation (e.g.
    ``F:/LLVM/`` on Windows, ``/usr/lib/llvm-20`` on Linux).  The function
    expects the following layout::

        {LLVMPosition}/bin/llvm-config(.exe)
        {LLVMPosition}/include/
        {LLVMPosition}/lib/

    Both library naming conventions are understood (MSVC ``NAME.lib`` and GNU
    ``libNAME.a``), so the same configuration serves the MinGW build on
    Windows and the g++ build on Linux/macOS.

    ``EnableLld`` (default) links with the lld found next to llvm-config when
    it is there; ``--no-lld`` turns it off and the build uses GNU ld exactly
    as before. A missing lld is not an error -- the flag string just stays
    empty.
    """
    global LLVMLibs, LLVMCommand, LLVMIncludeCommand, LLVMLinkerFlags

    # Normalise trailing slashes so os.path.join produces clean paths.
    LLVMPosition = LLVMPosition.rstrip("/\\")

    LlvmConfigExe = os.path.join(LLVMPosition, "bin", "llvm-config")
    if _IsWindows():
        LlvmConfigExe += ".exe"

    if not os.path.exists(LlvmConfigExe):
        Logger.Log(
            LogLevelEnum.Error,
            f"llvm-config not found at '{LlvmConfigExe}'. "
            f"Check --llvm-position (got '{LLVMPosition}').",
            True,
            -1,
        )

    LibraryDir: str = _LibraryDir(LlvmConfigExe, LLVMPosition)

    # "all" is what a compiler build wants (it reaches into most of LLVM), and
    # --link-static keeps the result independent of whether the install also
    # ships a shared libLLVM.
    Components, MissingComponents = _ComponentFlags(
        _RunLLVMConfig(LlvmConfigExe, ["--libnames", "--link-static", "all"]).split(),
        LibraryDir,
    )
    System, BridgedSystem, MissingSystem = _SystemFlags(
        _RunLLVMConfig(LlvmConfigExe, ["--system-libs", "--link-static"]).split()
    )

    if MissingComponents:
        Logger.Log(
            LogLevelEnum.Warning,
            "LLVM components not installed, left out of the link: "
            + " ".join(MissingComponents),
        )

    if BridgedSystem:
        Logger.Log(
            LogLevelEnum.Info,
            "Linking the runtime library for system libraries without a "
            "development one (install their -dev packages for a fully static "
            "link): " + ", ".join(BridgedSystem),
        )

    if MissingSystem:
        Logger.Log(
            LogLevelEnum.Warning,
            "LLVM system libraries that are nowhere on this machine, left out "
            "of the link: " + " ".join(MissingSystem),
        )

    Extra: List[str] = []
    if _IsWindows():
        # MinGW runtime pieces an MSVC-built LLVM expects, plus zstd: see
        # _ZstdLibArgument. None of them exist on Linux/macOS, where
        # llvm-config has already reported the system libraries above.
        Extra = [
            "-lwinpthread",
            "-lmingwex",
            "-lmsvcr120",
            "-lz",
            _ZstdLibArgument(),
        ]

    LLVMLibs = " ".join(Components + System + Extra)
    LLVMIncludeCommand = f"-I{LLVMPosition}/include"
    LLVMCommand = f"{LLVMIncludeCommand} -L{LibraryDir}/ {LLVMLibs}"

    # -B pins the search directory: g++ looks for ld.lld by NAME, and PATH may
    # hold a different LLVM than the one we compile against.
    Lld: str = _FindLld(LLVMPosition) if EnableLld else ""
    LLVMLinkerFlags = f"-B{LLVMPosition}/bin -fuse-ld=lld" if Lld else ""
    if LLVMLinkerFlags:
        Logger.Log(LogLevelEnum.Info, f"Linking with lld ({Lld}).")
