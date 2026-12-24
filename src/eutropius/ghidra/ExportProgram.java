// Writes a program as C++ that can be indexed: every function as the decompiler sees it, a header
// that declares them all, and the tables of function pointers, which is where virtual methods are.
// @category Export

import ghidra.app.decompiler.DecompInterface;
import ghidra.app.decompiler.DecompileOptions;
import ghidra.app.decompiler.DecompileResults;
import ghidra.app.decompiler.parallel.DecompileConfigurer;
import ghidra.app.decompiler.parallel.DecompilerCallback;
import ghidra.app.decompiler.parallel.ParallelDecompiler;
import ghidra.app.script.GhidraScript;
import ghidra.program.model.address.Address;
import ghidra.program.model.listing.Function;
import ghidra.program.model.mem.MemoryBlock;
import ghidra.program.model.symbol.Symbol;
import ghidra.util.task.TaskMonitor;
import java.io.File;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

public class ExportProgram extends GhidraScript {
    private static final int FUNCTIONS_PER_FILE = 400;
    private static final int SECONDS_PER_FUNCTION = 60;

    private record Decompiled(Address entry, String signature, String body) {}

    @Override
    protected void run() throws Exception {
        File folder = new File(getScriptArgs()[0]);
        folder.mkdirs();
        List<Decompiled> functions = decompile();
        try (PrintWriter header = open(folder, "program.h")) {
            header.println("#pragma once");
            header.println("#include \"tables.h\"");
            for (Decompiled function : functions) {
                header.println(function.signature());
            }
        }
        for (int first = 0; first < functions.size(); first += FUNCTIONS_PER_FILE) {
            String name = String.format("functions_%04d.cpp", first / FUNCTIONS_PER_FILE);
            try (PrintWriter out = open(folder, name)) {
                out.println("#include \"program.h\"");
                int last = Math.min(first + FUNCTIONS_PER_FILE, functions.size());
                for (Decompiled function : functions.subList(first, last)) {
                    out.println("\n// " + function.entry());
                    out.println(function.body().strip());
                }
            }
        }
        try (PrintWriter out = open(folder, "tables.cpp");
                PrintWriter header = open(folder, "tables.h")) {
            out.println("#include \"program.h\"");
            header.println("#pragma once");
            writeTables(out, header);
        }
        println("exported " + functions.size() + " functions to " + folder);
    }

    private PrintWriter open(File folder, String name) throws Exception {
        return new PrintWriter(new File(folder, name), StandardCharsets.UTF_8);
    }

    private List<Decompiled> decompile() throws Exception {
        DecompileConfigurer configurer = decompiler -> {
            decompiler.toggleCCode(true);
            DecompileOptions options = new DecompileOptions();
            options.grabFromProgram(currentProgram);
            decompiler.setOptions(options);
        };
        DecompilerCallback<Decompiled> callback = new DecompilerCallback<>(currentProgram, configurer) {
            @Override
            public Decompiled process(DecompileResults results, TaskMonitor unused) {
                Function function = results.getFunction();
                if (function.isThunk()) {
                    String name = function.getName(true);
                    String target = function.getThunkedFunction(false).getName(true);
                    return new Decompiled(function.getEntryPoint(), "void " + name + "(...);",
                        "void " + name + "(...)\n{\n  " + target + "();\n}");
                }
                if (results.getDecompiledFunction() == null) {
                    String name = function.getName(true);
                    return new Decompiled(function.getEntryPoint(), "void " + name + "(...);",
                        "void " + name + "(...)\n{\n  /* not decompiled */\n}");
                }
                return new Decompiled(function.getEntryPoint(),
                    results.getDecompiledFunction().getSignature().strip(),
                    results.getDecompiledFunction().getC());
            }
        };
        callback.setTimeout(SECONDS_PER_FUNCTION);
        try {
            List<Function> functions = new ArrayList<>();
            currentProgram.getFunctionManager().getFunctions(true).forEach(functions::add);
            List<Decompiled> found = new ArrayList<>(
                ParallelDecompiler.decompileFunctions(callback, functions, monitor));
            found.removeIf(function -> function == null);
            found.sort((a, b) -> a.entry().compareTo(b.entry()));
            return found;
        } finally {
            callback.dispose();
        }
    }

    /** A row of pointers to functions, named as the decompiler names its first place. */
    private void writeTables(PrintWriter out, PrintWriter header) throws Exception {
        int step = currentProgram.getDefaultPointerSize();
        for (MemoryBlock block : currentProgram.getMemory().getBlocks()) {
            if (block.isExecute() || !block.isInitialized() || !block.isLoaded()) {
                continue;
            }
            List<String> row = new ArrayList<>();
            Address start = null;
            Address at = block.getStart();
            while (at != null && block.getEnd().subtract(at) >= step - 1) {
                Function function = pointed(at, step);
                boolean isNamed = getSymbolAt(at) != null && hasReferences(at);
                if (start != null && (function == null || isNamed)) {
                    writeRow(out, header, start, row);
                    start = null;
                }
                if (function != null) {
                    if (start == null) {
                        start = at;
                        row.clear();
                    }
                    row.add("&" + function.getName(true));
                }
                try {
                    at = at.addNoWrap(step);
                } catch (Exception end) {
                    break;
                }
            }
            if (start != null) {
                writeRow(out, header, start, row);
            }
        }
    }

    private boolean hasReferences(Address at) {
        return currentProgram.getReferenceManager().hasReferencesTo(at);
    }

    private Function pointed(Address at, int step) throws Exception {
        long value = step == 8
            ? currentProgram.getMemory().getLong(at)
            : currentProgram.getMemory().getInt(at) & 0xffffffffL;
        try {
            return getFunctionAt(toAddr(value));
        } catch (Exception outside) {
            return null;
        }
    }

    private void writeRow(
            PrintWriter out, PrintWriter header, Address start, List<String> row) {
        Symbol symbol = getSymbolAt(start);
        String name = symbol == null ? "PTR_" + start : symbol.getName(true);
        out.println("\n// " + start);
        header.println("extern void *" + name + "[" + row.size() + "];");
        out.println("void *" + name + "[" + row.size() + "] = {");
        out.println("  " + String.join(",\n  ", row));
        out.println("};");
    }
}
