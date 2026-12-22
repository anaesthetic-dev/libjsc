"""Build the JSCOnly shared C API and assemble a development SDK."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile

from check_size import check_size


WINDOWS_STACK_BASE = '0ef2dfd32038fb7e7b997883a4b67fc881c20fd9'
WINDOWS_STACK_BACKPORT = 'a6331649580b67f2af8a827f0eb89f73422fea55'

WINDOWS_SIZE_FLAGS = ('/O1', '/Os', '/Gy', '/Gw', '-flto=thin')
LINUX_SIZE_FLAGS = ('-Os', '-ffunction-sections', '-fdata-sections', '-flto=thin')

PUBLIC_API_HEADERS = (
    'JavaScript.h',
    'JSBase.h',
    'JSContextRef.h',
    'JSObjectRef.h',
    'JSStringRef.h',
    'JSTypedArray.h',
    'JSValueRef.h',
    'WebKitAvailability.h',
)

SHIM_C_SOURCE = """\
#include <stdbool.h>
#include <stdlib.h>

#if defined(_MSC_VER)
#define JSC_ALIGN(n) __declspec(align(n))
#else
#define JSC_ALIGN(n) __attribute__((aligned(n)))
#endif

JSC_ALIGN(16) unsigned char Bun__removableFeatureState[536] = {0};

void Bun__throwForRemovedFeature(void) { abort(); }
void Bun__throwForRemovedFunction(void) { abort(); }
void Bun__abortForRemovedFeature(void) { abort(); }
void Bun__didFinishFirstCollectionOfCompiledProgram(void) {}

#if defined(_WIN32)
typedef struct mi_theap_s mi_theap_t;
extern mi_theap_t* mi_theap_get_default(void);
extern void mi_theap_collect(mi_theap_t* theap, bool force);

void mi_on_thread_idle(void) {
    mi_theap_collect(mi_theap_get_default(), false);
}
#endif
"""



def run(*args):
    print('+', ' '.join(str(a) for a in args), flush=True)
    subprocess.run([str(arg) for arg in args], check=True)


@dataclass(frozen=True, order=True)
class ApiExport:
    name: str
    is_data: bool = False


def extract_c_api_exports(api_dir: Path) -> list[ApiExport]:
    """Collect public functions and extern data, preserving their export kind."""
    comment_re = re.compile(r'/\*.*?\*/|//[^\n]*', re.DOTALL)
    function_re = re.compile(
        r'JS_EXPORT\s+(?:(?!;).)*?\b(JS[A-Z][A-Za-z0-9_]*)\s*\(',
        re.DOTALL,
    )
    # Public data declarations do not have a function parameter list and need
    # not start with JS (notably kJSClassDefinitionEmpty in JSObjectRef.h).
    data_re = re.compile(
        r'JS_EXPORT\s+extern\s+[^;()]+?\b([A-Za-z_][A-Za-z0-9_]*)\s*;',
    )
    exports = set()
    for name in PUBLIC_API_HEADERS:
        header = api_dir / name
        if not header.is_file():
            continue
        text = comment_re.sub('', header.read_text(encoding='utf-8', errors='replace'))
        for match in function_re.finditer(text):
            exports.add(ApiExport(match.group(1)))
        for match in data_re.finditer(text):
            exports.add(ApiExport(match.group(1), is_data=True))
    if not exports:
        raise RuntimeError('No JS_EXPORT symbols found in API headers')
    return sorted(exports)


def apply_windows_stack_backport(source: Path) -> None:
    patch = Path(__file__).with_name('windows-stack-precommit.patch')
    cmd = ['git', '-C', str(source), 'apply']
    applied = subprocess.run([*cmd, '--reverse', '--check', '--', str(patch)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if applied.returncode != 0:
        run(*cmd, '--', patch)


def patch_js_global_context_release(source: Path) -> None:
    """Ensure JSGlobalContextRelease holds JSLockHolder and drains RunLoop on teardown."""
    ctx_cpp = source / 'Source/JavaScriptCore/API/JSContextRef.cpp'
    text = ctx_cpp.read_text(encoding='utf-8')
    include_anchor = '#include <wtf/text/StringBuilder.h>'
    if include_anchor not in text:
        raise RuntimeError(f'Missing include anchor in {ctx_cpp}')
    if '#include <wtf/RunLoop.h>' not in text:
        text = text.replace(
            include_anchor,
            include_anchor + '\n#include <wtf/FastMalloc.h>\n#include <wtf/RunLoop.h>',
            1,
        )

    old_group_release = (
        'void JSContextGroupRelease(JSContextGroupRef group)\n'
        '{\n'
        '    VM& vm = *toJS(group);\n\n'
        '    JSLockHolder locker(&vm);\n'
        '    vm.derefSuppressingSaferCPPChecking();\n'
        '}'
    )
    new_group_release = (
        'void JSContextGroupRelease(JSContextGroupRef group)\n'
        '{\n'
        '    if (!group)\n'
        '        return;\n'
        '    bool shouldCycle = false;\n'
        '    {\n'
        '        VM& vm = *toJS(group);\n'
        '        JSLockHolder locker(&vm);\n'
        '        shouldCycle = !vm.entryScope && vm.runLoop().isCurrent();\n'
        '        vm.derefSuppressingSaferCPPChecking();\n'
        '    }\n'
        '    if (shouldCycle) {\n'
        '        WTF::RunLoop::cycle();\n'
        '        WTF::releaseFastMallocFreeMemory();\n'
        '    }\n'
        '}'
    )
    if old_group_release in text:
        text = text.replace(old_group_release, new_group_release, 1)
    elif 'WTF::releaseFastMallocFreeMemory();' not in text:
        raise RuntimeError(f'Cannot find JSContextGroupRelease body in {ctx_cpp}')

    old_ctx_release = (
        'void JSGlobalContextRelease(JSGlobalContextRef ctx)\n'
        '{\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n\n\n'
        '    bool protectCountIsZero = vm.heap.unprotect(globalObject);\n'
        '    if (protectCountIsZero)\n'
        '        vm.heap.reportAbandonedObjectGraph();\n'
        '    vm.derefSuppressingSaferCPPChecking();\n'
        '}'
    )
    new_ctx_release = (
        'void JSGlobalContextRelease(JSGlobalContextRef ctx)\n'
        '{\n'
        '    if (!ctx)\n'
        '        return;\n'
        '    bool shouldCycle = false;\n'
        '    {\n'
        '        JSLockHolder locker(toJS(ctx));\n'
        '        JSGlobalObject* globalObject = toJS(ctx);\n'
        '        VM& vm = globalObject->vm();\n'
        '        shouldCycle = !vm.entryScope && vm.runLoop().isCurrent();\n\n'
        '        bool protectCountIsZero = vm.heap.unprotect(globalObject);\n'
        '        if (protectCountIsZero)\n'
        '            vm.heap.reportAbandonedObjectGraph();\n'
        '        vm.derefSuppressingSaferCPPChecking();\n'
        '    }\n'
        '    if (shouldCycle) {\n'
        '        WTF::RunLoop::cycle();\n'
        '        WTF::releaseFastMallocFreeMemory();\n'
        '    }\n'
        '}'
    )
    if old_ctx_release in text:
        text = text.replace(old_ctx_release, new_ctx_release, 1)
    elif 'JSLockHolder locker(toJS(ctx));' not in text:
        raise RuntimeError(f'Cannot find JSGlobalContextRelease body in {ctx_cpp}')

    ctx_cpp.write_text(text, encoding='utf-8', newline='\n')
    print('Patched JSContextRef.cpp for locked teardown and RunLoop drain')


def patch_c_api_gc_and_runloop(source: Path) -> None:
    """Make JSGarbageCollect perform synchronous full GC + allocator scavenge and pump RunLoop."""
    base_cpp = source / 'Source/JavaScriptCore/API/JSBase.cpp'
    text = base_cpp.read_text(encoding='utf-8')
    include_anchor = '#include "SourceCode.h"'
    if include_anchor not in text:
        raise RuntimeError(f'Missing include anchor in {base_cpp}')
    if '#include <wtf/RunLoop.h>' not in text:
        text = text.replace(
            include_anchor,
            include_anchor
            + '\n#include <wtf/FastMalloc.h>\n#include <wtf/MonotonicTime.h>\n#include <wtf/RunLoop.h>',
            1,
        )

    helper_anchor = 'JSValueRef JSEvaluateScriptInternal('
    helper_fn = (
        'static void cycleRunLoopIfDueFromEval(VM& vm, bool topLevel)\n'
        '{\n'
        '    if (!topLevel || vm.entryScope || !vm.runLoop().isCurrent())\n'
        '        return;\n'
        '    thread_local WTF::MonotonicTime lastCycle;\n'
        '    WTF::MonotonicTime now = WTF::MonotonicTime::now();\n'
        '    if (lastCycle && now - lastCycle < WTF::Seconds(0.1))\n'
        '        return;\n'
        '    lastCycle = now;\n'
        '    WTF::RunLoop::cycle();\n'
        '}\n\n'
    )
    if 'cycleRunLoopIfDueFromEval' not in text:
        if helper_anchor not in text:
            raise RuntimeError(f'Missing evaluate anchor in {base_cpp}')
        text = text.replace(helper_anchor, helper_fn + helper_anchor, 1)

    old_eval = (
        '    // We keep the lock here\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    JSLockHolder locker(globalObject->vm());\n'
        '    startingLineNumber = std::max(1, startingLineNumber);\n\n'
        '    auto sourceURL = sourceURLString ? URL({ }, sourceURLString->string()) : URL();\n'
        '    SourceCode source = makeSource(script->string(), SourceOrigin { sourceURL }, SourceTaintedOrigin::Untainted, sourceURL.string(), TextPosition(OrdinalNumber::fromOneBasedInt(startingLineNumber), OrdinalNumber()));\n\n'
        '    return JSEvaluateScriptInternal(locker, ctx, thisObject, source, exception);'
    )
    new_eval = (
        '    // We keep the lock here\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n'
        '    bool topLevel = !vm.entryScope;\n'
        '    startingLineNumber = std::max(1, startingLineNumber);\n\n'
        '    auto sourceURL = sourceURLString ? URL({ }, sourceURLString->string()) : URL();\n'
        '    SourceCode source = makeSource(script->string(), SourceOrigin { sourceURL }, SourceTaintedOrigin::Untainted, sourceURL.string(), TextPosition(OrdinalNumber::fromOneBasedInt(startingLineNumber), OrdinalNumber()));\n\n'
        '    JSValueRef result = JSEvaluateScriptInternal(locker, ctx, thisObject, source, exception);\n'
        '    cycleRunLoopIfDueFromEval(vm, topLevel);\n'
        '    return result;'
    )
    if old_eval in text:
        text = text.replace(old_eval, new_eval, 1)
    elif 'cycleRunLoopIfDueFromEval(vm, topLevel);' not in text:
        raise RuntimeError(f'Cannot find JSEvaluateScript body in {base_cpp}')

    old_gc = (
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n\n\n'
        '    vm.heap.reportAbandonedObjectGraph();'
    )
    new_gc = (
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    bool shouldCycle = false;\n'
        '    {\n'
        '        JSLockHolder locker(vm);\n'
        '        if (!vm.entryScope && !vm.heap.currentThreadIsDoingGCWork())\n'
        '            vm.clearLastException();\n'
        '        if (!vm.heap.currentThreadIsDoingGCWork())\n'
        '            vm.heap.collectNow(Sync, CollectionScope::Full);\n'
        '        shouldCycle = !vm.entryScope && vm.runLoop().isCurrent();\n'
        '    }\n'
        '    WTF::releaseFastMallocFreeMemory();\n'
        '    if (shouldCycle)\n'
        '        WTF::RunLoop::cycle();'
    )
    if old_gc in text:
        text = text.replace(old_gc, new_gc, 1)
    elif 'WTF::releaseFastMallocFreeMemory();' not in text:
        raise RuntimeError(f'Cannot find JSGarbageCollect body in {base_cpp}')

    old_sync_debug = (
        'void JSSynchronousGarbageCollectForDebugging(JSContextRef ctx)\n'
        '{\n'
        '    if (!ctx)\n'
        '        return;\n\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n\n'
        '    vm.heap.collectNow(Sync, CollectionScope::Full);\n'
        '}\n\n'
        'void JSSynchronousEdenCollectForDebugging(JSContextRef ctx)\n'
        '{\n'
        '    if (!ctx)\n'
        '        return;\n\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n\n'
        '    vm.heap.collectSync(CollectionScope::Eden);\n'
        '}'
    )
    new_sync_debug = (
        'void JSSynchronousGarbageCollectForDebugging(JSContextRef ctx)\n'
        '{\n'
        '    if (!ctx)\n'
        '        return;\n\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n\n'
        '    vm.heap.collectNow(Sync, CollectionScope::Full);\n'
        '}\n\n'
        'void JSSynchronousEdenCollectForDebugging(JSContextRef ctx)\n'
        '{\n'
        '    if (!ctx)\n'
        '        return;\n\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n\n'
        '    vm.heap.collectSync(CollectionScope::Eden);\n'
        '}'
    )
    if old_sync_debug in text:
        text = text.replace(old_sync_debug, new_sync_debug, 1)

    base_cpp.write_text(text, encoding='utf-8', newline='\n')

    obj_cpp = source / 'Source/JavaScriptCore/API/JSObjectRef.cpp'
    obj_text = obj_cpp.read_text(encoding='utf-8')
    obj_inc_anchor = '#include "RegExpConstructor.h"'
    if obj_inc_anchor not in obj_text:
        raise RuntimeError(f'Missing include anchor in {obj_cpp}')
    if '#include <wtf/RunLoop.h>' not in obj_text:
        obj_text = obj_text.replace(
            obj_inc_anchor,
            obj_inc_anchor + '\n#include <wtf/MonotonicTime.h>\n#include <wtf/RunLoop.h>',
            1,
        )

    call_helper_anchor = 'JSValueRef JSObjectCallAsFunction('
    call_helper_fn = (
        'static void cycleRunLoopIfDueFromCall(VM& vm, bool topLevel)\n'
        '{\n'
        '    if (!topLevel || vm.entryScope || !vm.runLoop().isCurrent())\n'
        '        return;\n'
        '    thread_local WTF::MonotonicTime lastCycle;\n'
        '    WTF::MonotonicTime now = WTF::MonotonicTime::now();\n'
        '    if (lastCycle && now - lastCycle < WTF::Seconds(0.1))\n'
        '        return;\n'
        '    lastCycle = now;\n'
        '    WTF::RunLoop::cycle();\n'
        '}\n\n'
    )
    if 'cycleRunLoopIfDueFromCall' not in obj_text:
        if call_helper_anchor not in obj_text:
            raise RuntimeError(f'Missing call anchor in {obj_cpp}')
        obj_text = obj_text.replace(call_helper_anchor, call_helper_fn + call_helper_anchor, 1)

    old_call_fn = (
        'JSValueRef JSObjectCallAsFunction(JSContextRef ctx, JSObjectRef object, JSObjectRef thisObject, size_t argumentCount, const JSValueRef arguments[], JSValueRef* exception)\n'
        '{\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n'
        '    auto scope = DECLARE_TOP_EXCEPTION_SCOPE(vm);'
    )
    new_call_fn = (
        'JSValueRef JSObjectCallAsFunction(JSContextRef ctx, JSObjectRef object, JSObjectRef thisObject, size_t argumentCount, const JSValueRef arguments[], JSValueRef* exception)\n'
        '{\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n'
        '    bool topLevel = !vm.entryScope;\n'
        '    auto scope = DECLARE_TOP_EXCEPTION_SCOPE(vm);'
    )
    old_call_ret = (
        '    JSValueRef result = toRef(globalObject, profiledCall(globalObject, ProfilingReason::API, jsObject, callData, jsThisObject, argList));\n'
        '    if (handleExceptionIfNeeded(scope, ctx, exception) == ExceptionStatus::DidThrow)\n'
        '        result = nullptr;\n'
        '    return result;'
    )
    new_call_ret = (
        '    JSValueRef result = toRef(globalObject, profiledCall(globalObject, ProfilingReason::API, jsObject, callData, jsThisObject, argList));\n'
        '    if (handleExceptionIfNeeded(scope, ctx, exception) == ExceptionStatus::DidThrow)\n'
        '        result = nullptr;\n'
        '    cycleRunLoopIfDueFromCall(vm, topLevel);\n'
        '    return result;'
    )
    if old_call_fn in obj_text and old_call_ret in obj_text:
        obj_text = obj_text.replace(old_call_fn, new_call_fn, 1)
        obj_text = obj_text.replace(old_call_ret, new_call_ret, 1)
    elif 'cycleRunLoopIfDueFromCall(vm, topLevel);' not in obj_text:
        raise RuntimeError(f'Cannot find JSObjectCallAsFunction body in {obj_cpp}')

    old_ctor_fn = (
        'JSObjectRef JSObjectCallAsConstructor(JSContextRef ctx, JSObjectRef object, size_t argumentCount, const JSValueRef arguments[], JSValueRef* exception)\n'
        '{\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n'
        '    auto scope = DECLARE_TOP_EXCEPTION_SCOPE(vm);'
    )
    new_ctor_fn = (
        'JSObjectRef JSObjectCallAsConstructor(JSContextRef ctx, JSObjectRef object, size_t argumentCount, const JSValueRef arguments[], JSValueRef* exception)\n'
        '{\n'
        '    JSGlobalObject* globalObject = toJS(ctx);\n'
        '    VM& vm = globalObject->vm();\n'
        '    JSLockHolder locker(vm);\n'
        '    bool topLevel = !vm.entryScope;\n'
        '    auto scope = DECLARE_TOP_EXCEPTION_SCOPE(vm);'
    )
    old_ctor_ret = (
        '    JSObjectRef result = toRef(profiledConstruct(globalObject, ProfilingReason::API, jsObject, constructData, argList));\n'
        '    if (handleExceptionIfNeeded(scope, ctx, exception) == ExceptionStatus::DidThrow)\n'
        '        result = nullptr;\n'
        '    return result;'
    )
    new_ctor_ret = (
        '    JSObjectRef result = toRef(profiledConstruct(globalObject, ProfilingReason::API, jsObject, constructData, argList));\n'
        '    if (handleExceptionIfNeeded(scope, ctx, exception) == ExceptionStatus::DidThrow)\n'
        '        result = nullptr;\n'
        '    cycleRunLoopIfDueFromCall(vm, topLevel);\n'
        '    return result;'
    )
    if old_ctor_fn in obj_text and old_ctor_ret in obj_text:
        obj_text = obj_text.replace(old_ctor_fn, new_ctor_fn, 1)
        obj_text = obj_text.replace(old_ctor_ret, new_ctor_ret, 1)
    elif obj_text.count('cycleRunLoopIfDueFromCall(vm, topLevel);') < 2:
        raise RuntimeError(f'Cannot find JSObjectCallAsConstructor body in {obj_cpp}')

    obj_cpp.write_text(obj_text, encoding='utf-8', newline='\n')
    print('Patched JSBase.cpp and JSObjectRef.cpp for synchronous GC and RunLoop pumping')


def neutralize_windows_declspec_in_internal_macros(source: Path) -> None:
    """Prevent internal WTF_EXPORT_PRIVATE / JS_EXPORT_PRIVATE from expanding to
    __declspec(dllimport/dllexport) on Windows static & generator targets.
    Public C-API symbols are exported via JavaScriptCore.def at link time.
    """
    export_macros = source / 'Source/WTF/wtf/ExportMacros.h'
    text = export_macros.read_text(encoding='utf-8')
    text = text.replace('#define WTF_EXPORT_DECLARATION __declspec(dllexport)',
                        '#define WTF_EXPORT_DECLARATION')
    text = text.replace('#define WTF_IMPORT_DECLARATION __declspec(dllimport)',
                        '#define WTF_IMPORT_DECLARATION')
    export_macros.write_text(text, encoding='utf-8')


def disable_extractor_lto(source: Path, windows: bool) -> None:
    """Offlineasm reads the native executables to recover its settings and offsets."""
    path = source / 'Source/JavaScriptCore/CMakeLists.txt'
    original = path.read_text(encoding='utf-8')
    patched = original
    flag = '/clang:-fno-lto' if windows else '-fno-lto'
    for target in ('LLIntSettingsExtractor', 'LLIntOffsetsExtractor'):
        anchor = f'WEBKIT_EXECUTABLE({target})'
        marker = f'\n# Keep {target} out of ThinLTO for offlineasm.'
        config = f'{marker}\ntarget_compile_options({target} PRIVATE {flag})'
        if patched.count(anchor) != 1:
            raise RuntimeError(f'Cannot find the unique WebKit target for {target}')
        patched = re.sub(re.escape(marker) + r'\ntarget_compile_options\([^\n]*\)', '', patched)
        patched = patched.replace(anchor, anchor + config, 1)
    if patched != original:
        path.write_text(patched, encoding='utf-8', newline='\n')


def release_flags(compile_options: tuple[str, ...]) -> list[str]:
    options = ' '.join((*compile_options, '-DNDEBUG'))
    return [f'-DCMAKE_{language}_FLAGS_RELEASE={options}' for language in ('C', 'CXX')]


def llvm_tool_flags(windows: bool) -> list[str]:
    if windows:
        tools = (('LINKER', 'lld-link'), ('AR', 'llvm-lib'))
    else:
        tools = (('AR', 'llvm-ar-21'), ('RANLIB', 'llvm-ranlib-21'))
    flags = []
    for variable, name in tools:
        executable = shutil.which(name)
        if not executable:
            raise RuntimeError(f'ThinLTO requires {name} on PATH')
        # Keep the invoked name because llvm-ranlib can be a symlink to llvm-ar.
        flags.append(f'-DCMAKE_{variable}={Path(executable).absolute().as_posix()}')
    return flags


def ensure_windows_mimalloc(source: Path, build: Path, jobs: int) -> Path:
    mi_src = source / 'Source/bmalloc/mimalloc/mimalloc'
    mi_build = build / 'mimalloc-md'
    run(
        'cmake', '-S', mi_src, '-B', mi_build, '-G', 'Ninja',
        '-DCMAKE_BUILD_TYPE=Release',
        '-DCMAKE_C_COMPILER=clang-cl',
        '-DCMAKE_CXX_COMPILER=clang-cl',
        '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL',
        *llvm_tool_flags(windows=True),
        *release_flags(WINDOWS_SIZE_FLAGS),
        '-DMI_OVERRIDE=OFF',
        '-DMI_BUILD_SHARED=OFF',
        '-DMI_BUILD_STATIC=ON',
        '-DMI_BUILD_OBJECT=OFF',
        '-DMI_BUILD_TESTS=OFF',
    )
    run('cmake', '--build', mi_build, '--config', 'Release', '--parallel', jobs)
    built = list(mi_build.rglob('mimalloc*.lib'))
    if not built:
        raise RuntimeError('Failed to build mimalloc static library on Windows')
    return built[0]


def link_shared_library(
    windows: bool,
    source: Path,
    build: Path,
    sdk: Path,
    icu: Path | None,
    exports: list[ApiExport],
    jobs: int,
) -> Path:
    shim_c = build / 'shim.c'
    shim_c.write_text(SHIM_C_SOURCE, encoding='utf-8')

    if windows:
        shim_obj = build / 'shim.obj'
        run('clang-cl', '/MD', '/DNDEBUG', *WINDOWS_SIZE_FLAGS, '/c', shim_c, f'/Fo{shim_obj}')

        def_file = build / 'JavaScriptCore.def'
        # DATA is required for the import library to describe variables rather
        # than generate function thunks for them.
        def_lines = ['LIBRARY JavaScriptCore', 'EXPORTS'] + [
            f'    {symbol.name}' + (' DATA' if symbol.is_data else '')
            for symbol in exports
        ]
        def_file.write_text('\n'.join(def_lines) + '\n', encoding='ascii')

        mimalloc_lib = ensure_windows_mimalloc(source, build, jobs)
        lib_dir = build / 'lib'
        static_libs = [
            lib_dir / 'JavaScriptCore.lib',
            lib_dir / 'WTF.lib',
            lib_dir / 'bmalloc.lib',
            mimalloc_lib,
        ]
        for i, lib in enumerate(static_libs):
            if not lib.is_file():
                found = list(build.rglob(lib.name))
                if not found:
                    raise RuntimeError(f'Missing static library: {lib.name}')
                static_libs[i] = found[0]

        icu_libs = []
        for name in ('icuin.lib', 'icuuc.lib', 'icudt.lib'):
            candidates = [icu / 'lib' / filename for filename in (name, f's{name}')]
            library = next((path for path in candidates if path.is_file()), None)
            if library is None:
                raise RuntimeError(f'Missing {name} or s{name} in {icu / "lib"}')
            icu_libs.append(library)

        dll_out = sdk / 'bin/JavaScriptCore.dll'
        imp_out = sdk / 'lib/JavaScriptCore.lib'
        sys_libs = [
            'winmm.lib', 'ws2_32.lib', 'dbghelp.lib', 'advapi32.lib',
            'user32.lib', 'shell32.lib', 'ole32.lib', 'oleaut32.lib',
            'uuid.lib', 'bcrypt.lib', 'ntdll.lib', 'synchronization.lib',
        ]
        run(
            'lld-link', '/DLL',
            f'/DEF:{def_file}',
            f'/OUT:{dll_out}',
            f'/IMPLIB:{imp_out}',
            '/MACHINE:X64', '/NOLOGO', '/INCREMENTAL:NO', '/OPT:REF', '/OPT:ICF',
            '/OPT:LLDLTOJOBS=2',
            shim_obj, *static_libs, *icu_libs, *sys_libs,
        )
        return dll_out
    else:
        shim_o = build / 'shim.o'
        run('clang-21', '-fPIC', '-DNDEBUG', *LINUX_SIZE_FLAGS, '-c', shim_c, '-o', shim_o)

        ver_file = build / 'JavaScriptCore.map'
        ver_lines = ['{', '  global:'] + [f'    {symbol.name};' for symbol in exports] + ['  local:', '    *;', '};']
        ver_file.write_text('\n'.join(ver_lines) + '\n', encoding='ascii')

        lib_dir = build / 'lib'
        static_libs = [
            lib_dir / 'libJavaScriptCore.a',
            lib_dir / 'libWTF.a',
            lib_dir / 'libbmalloc.a',
        ]
        for i, lib in enumerate(static_libs):
            if not lib.is_file():
                found = list(build.rglob(lib.name))
                if not found:
                    raise RuntimeError(f'Missing static archive: {lib.name}')
                static_libs[i] = found[0]

        icu_libs = []
        for name in ('libicui18n.a', 'libicuuc.a', 'libicudata.a'):
            lib = icu / 'lib' / name
            if not lib.is_file():
                raise RuntimeError(f'Missing static ICU archive: {lib}')
            icu_libs.append(lib)

        so_out = sdk / 'lib/libJavaScriptCore.so'
        u_flags = [f'-Wl,-u,{symbol.name}' for symbol in exports]
        # Static ICU, libstdc++, libgcc, and libatomic stay private under the
        # version script so the shared library only depends on core glibc libs.
        run(
            'clang++-21', '-shared', '-fuse-ld=lld-21', '-Os', '-flto=thin',
            '-o', so_out,
            f'-Wl,--version-script={ver_file}',
            '-Wl,-soname,libJavaScriptCore.so',
            '-Wl,--gc-sections', '-Wl,--icf=safe', '-Wl,--thinlto-jobs=2', '-Wl,-s',
            *u_flags,
            '-Wl,--start-group',
            shim_o, *static_libs, *icu_libs,
            '-Wl,--end-group',
            '-static-libstdc++', '-static-libgcc',
            '-Wl,-Bstatic', '-latomic', '-Wl,-Bdynamic',
            '-lpthread', '-ldl', '-lm',
        )
        return so_out


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--source', type=Path, default=Path('webkit'))
    parser.add_argument('--platform', required=True)
    parser.add_argument('--jobs', type=int, default=2)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    source = args.source.resolve()
    windows = platform.system() == 'Windows'
    if platform.machine().lower() not in ('amd64', 'x86_64'):
        raise RuntimeError('This SDK currently targets x64 only')
    if not re.fullmatch(r'[a-z0-9.-]+', args.platform):
        raise ValueError('Invalid platform name')
    build = root / 'build' / args.platform
    sdk = root / 'dist' / f'javascriptcore-{args.platform}'
    if sdk.exists():
        raise RuntimeError(f'Use a fresh package directory: {sdk}')
    revision = subprocess.check_output(
        ['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()

    schema_lists = source / 'Source/JavaScriptCore/aot/ir/AOTSchemaFiles.cmake'
    if b'\r\n' in schema_lists.read_bytes():
        raise RuntimeError('WebKit requires LF line endings. Clone it with '
                           'git -c core.autocrlf=false clone https://github.com/oven-sh/WebKit.git webkit')

    windows_stack_backport = windows and revision == WINDOWS_STACK_BASE
    if windows_stack_backport:
        apply_windows_stack_backport(source)
    patch_js_global_context_release(source)
    patch_c_api_gc_and_runloop(source)
    disable_extractor_lto(source, windows)

    if windows:
        neutralize_windows_declspec_in_internal_macros(source)
        options = source / 'Source/cmake/OptionsMSVC.cmake'
        original = options.read_text(encoding='utf-8')
        patched = re.sub(r'MultiThreadedDebug(?!DLL)', 'MultiThreadedDebugDLL', original)
        patched = re.sub(r'MultiThreaded(?!Debug|DLL)', 'MultiThreadedDLL', patched)
        if patched != original:
            options.write_text(patched, encoding='utf-8')

    flags = [
        '-DPORT=JSCOnly',
        '-DCMAKE_BUILD_TYPE=Release',
        '-DENABLE_STATIC_JSC=ON',
        '-DENABLE_FTL_JIT=ON',
        '-DENABLE_WEBASSEMBLY=ON',
        '-DUSE_BUN_JSC_ADDITIONS=ON',
        '-DUSE_BUN_EVENT_LOOP=OFF',
        '-DENABLE_REMOTE_INSPECTOR=OFF',
        '-DENABLE_JSC_GLIB_API=OFF',
        '-DENABLE_API_TESTS=OFF',
        '-DCMAKE_POSITION_INDEPENDENT_CODE=ON',
        # The SDK controls ThinLTO flags and excludes the offlineasm tools.
        '-DENABLE_LTO=OFF',
        '-DUSE_THIN_ARCHIVES=OFF',
    ]
    icu = Path(os.environ['ICU_ROOT']).resolve()
    if windows:
        flags += [
            '-DCMAKE_C_COMPILER=clang-cl',
            '-DCMAKE_CXX_COMPILER=clang-cl',
            *llvm_tool_flags(windows=True),
            *release_flags(WINDOWS_SIZE_FLAGS),
            '-DCMAKE_EXE_LINKER_FLAGS=/OPT:LLDLTOJOBS=2',
            '-DUSE_SYSTEM_MALLOC=OFF',
            '-DUSE_MIMALLOC=ON',
            '-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreadedDLL',
            '-DCMAKE_C_FLAGS=-DJS_NO_EXPORT -DENABLE_AOT=0 -DU_STATIC_IMPLEMENTATION=1',
            '-DCMAKE_CXX_FLAGS=-DJS_NO_EXPORT -DENABLE_AOT=0 -DU_STATIC_IMPLEMENTATION=1',
            f'-DICU_ROOT={icu}',
        ]
    else:
        flags += [
            '-DCMAKE_C_COMPILER=clang-21',
            '-DCMAKE_CXX_COMPILER=clang++-21',
            *llvm_tool_flags(windows=False),
            *release_flags(LINUX_SIZE_FLAGS),
            '-DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=lld-21 -Wl,--thinlto-jobs=2',
            '-DUSE_SYSTEM_MALLOC=ON',
            '-DUSE_MIMALLOC=OFF',
            '-DCMAKE_C_FLAGS=-DENABLE_AOT=0 -DU_STATIC_IMPLEMENTATION=1 -fPIC -ftls-model=global-dynamic',
            '-DCMAKE_CXX_FLAGS=-DENABLE_AOT=0 -DU_STATIC_IMPLEMENTATION=1 -fPIC -ftls-model=global-dynamic',
            f'-DICU_ROOT={icu}',
            f'-DCMAKE_PREFIX_PATH={icu}',
        ]

    run('cmake', '-S', source, '-B', build, '-G', 'Ninja', *flags)
    run('cmake', '--build', build, '--target', 'LLIntSettingsExtractor',
        'LLIntOffsetsExtractor', '--parallel', args.jobs)
    run('cmake', '--build', build, '--target', 'JavaScriptCore', '--parallel', args.jobs)

    for directory in ('include/JavaScriptCore', 'lib', 'bin', 'licenses'):
        (sdk / directory).mkdir(parents=True, exist_ok=True)

    api_dir = source / 'Source/JavaScriptCore/API'
    for header_name in PUBLIC_API_HEADERS:
        header_path = api_dir / header_name
        if header_path.is_file():
            shutil.copy2(header_path, sdk / 'include/JavaScriptCore' / header_name)
        else:
            found = list(build.rglob(header_name))
            if found:
                shutil.copy2(found[0], sdk / 'include/JavaScriptCore' / header_name)

    if not (sdk / 'include/JavaScriptCore/JavaScript.h').is_file():
        raise RuntimeError('JavaScriptCore API headers missing')

    exports = extract_c_api_exports(sdk / 'include/JavaScriptCore')
    binary = link_shared_library(windows, source, build, sdk, icu, exports, args.jobs)
    sizes = check_size(binary)

    # Static ICU is embedded inside the shared library on both platforms.
    if (icu / 'share/icu').is_dir():
        shutil.copytree(icu / 'share/icu', sdk / 'licenses/icu')

    for directory in (source, source / 'Source/JavaScriptCore', source / 'Source/WTF',
                      source / 'Source/bmalloc'):
        for pattern in ('LICENSE*', 'COPYING*'):
            for license_file in directory.glob(pattern):
                if license_file.is_file():
                    shutil.copy2(license_file, sdk / 'licenses' /
                                 f'{directory.name}-{license_file.name}')

    config = sdk / 'lib/cmake/JavaScriptCore'
    config.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / 'cmake/JavaScriptCoreConfig.cmake', config)
    shutil.copytree(root / 'examples', sdk / 'examples')
    shutil.copy2(root / 'README.md', sdk)
    (sdk / 'build-info.json').write_text(json.dumps({
        'repository': 'https://github.com/oven-sh/WebKit',
        'commit': revision,
        'webkit_backports': [WINDOWS_STACK_BACKPORT] if windows_stack_backport else [],
        'platform': args.platform,
        'linkage': 'shared',
        'configuration': 'Release',
        'bun_additions': True,
        'system_malloc': not windows,
        'allocator': 'mimalloc' if windows else 'system',
        'runtime': '/MD' if windows else 'glibc 2.35+, bundled static ICU, static libstdc++/libgcc/libatomic',
        'cmake_options': flags,
        'exported_symbols': len(exports),
        'sizes': sizes,
    }, indent=2) + '\n', encoding='utf-8')

    if windows:
        archive = Path(shutil.make_archive(str(sdk), 'zip', root_dir=sdk))
    else:
        archive = sdk.with_suffix(sdk.suffix + '.tar.gz')
        with tarfile.open(archive, 'w:gz') as tar:
            tar.add(sdk, arcname='.')

    digest = hashlib.sha256()
    with archive.open('rb') as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    checksum = digest.hexdigest()
    Path(str(archive) + '.sha256').write_text(
        f'{checksum}  {archive.name}\n', encoding='ascii')
    print(f'SDK: {archive}')


if __name__ == '__main__':
    main()
