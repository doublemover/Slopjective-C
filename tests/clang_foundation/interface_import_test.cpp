#include "native_target_test_support.h"
#include "compile_test_diagnostics.h"
#include "isolated_test_cases.h"
#include "clang_foundation/compile_session.h"
#include "clang_foundation/interface_artifact_io.h"
#include "clang_foundation/interface_codec.h"
#include "clang_foundation/interface_emitter.h"
#include "clang_foundation/interface_reparse_options.h"
#include "clang_foundation/runtime_interface_types.h"
#include "clang/Frontend/ASTUnit.h"
#include "clang/Tooling/Tooling.h"
#include "llvm/ADT/StringRef.h"
#include "llvm/ADT/ArrayRef.h"
#include "llvm/Support/Program.h"

#include <algorithm>
#include <cassert>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <string>

using namespace objc3::clang_foundation;
namespace fs = std::filesystem;

namespace {
CompileRequest ModuleRequest(const fs::path &input, const std::string &name,
                            const std::string &source) {
  CompileRequest request;
  request.input_path = input.string();
  request.source_text = source;
  request.language = BaseLanguage::ObjectiveC;
  request.objc3 = true;
  request.target_triple = OBJC3_TEST_NATIVE_LINUX_TARGET;
  request.objc_runtime = "gnustep-2.2";
  request.arguments = {"-std=c17"};
  request.emit_semantic_interface = true;
  request.module_name = name;
  request.package_identity = "test-package-v1";
  return request;
}

InterfaceImportInput ImportOf(const fs::path &path,
                              const InterfaceModuleIdentity &identity,
                              bool public_import = true) {
  InterfaceImportInput input;
  input.source_path = path.string();
  input.locked_identity = identity;
  input.public_import = public_import;
  return input;
}

CompileResult EmitModule(const fs::path &input, const fs::path &interface_path,
                         const std::string &name, const std::string &source,
                         const std::vector<InterfaceImportInput> &imports = {}) {
  auto request = ModuleRequest(input, name, source);
  request.imported_interfaces = imports;
  request.interface_output_path = interface_path.string();
  return Compile(request);
}

bool HasImported(const CompileResult &result, const std::string &name) {
  for (const auto &decl : result.imported_declarations)
    if (decl.qualified_name == name || decl.qualified_name.ends_with("::" + name))
      return true;
  return false;
}

void TestProviderReplayOmitsClientPCH() {
  InterfaceImportTarget target;
  const auto args = BuildInterfaceASTArguments(
      {"-include-pch", "client with spaces.pch", "-Xclang", "-include-pch",
       "-Xclang", "forwarded.pch", "-isystem", "owned headers", "-DABI_VERSION=42",
       "-Xclang", "-fno-spell-checking"},
      "objective-c++", "c++20", target);
  // The driver renders joined macro definitions as separate arguments.
  const std::vector<std::string> expected = {
      "-fsyntax-only", "-x", "objective-c++", "-std=c++20",
      "-isystem", "owned headers", "-D", "ABI_VERSION=42",
      "-Xclang", "-fno-spell-checking"};
  assert(args == expected);
}

void TestAArch64ReplayUsesEffectiveDriverTarget() {
  const auto root = fs::temp_directory_path() / "objc3-aarch64-interface-target";
  fs::create_directories(root);
  const auto path = root / "provider.objc3i";
  InterfaceImportTarget target;
  target.target_triple = "aarch64-unknown-linux-gnu";
  target.objc = target.objc3 = true;
  target.objc_runtime = "gnustep-2.2";
  target.ast_arguments = BuildInterfaceASTArguments({"--no-default-config", "--rtlib=libgcc"},
                                                   "objective-c", "c17", target);
  auto configured = target.ast_arguments;
  configured.push_back("--rtlib=compiler-rt");
  auto producer = clang::tooling::buildASTFromCodeWithArgs(
      "int versioned_api(int value);", configured, "provider.m");
  assert(producer && !producer->getDiagnostics().hasErrorOccurred());
  const auto &context = producer->getASTContext();
  assert(context.getTargetInfo().hasFeature("fmv"));
  auto artifact = EmitSemanticInterface(producer->getASTContext(), "test.EffectiveArm", "arm-target");
  assert(artifact.success);
  { std::ofstream source(path); source << artifact.source_bytes; assert(source.good()); }
  { std::ofstream sidecar(path.string() + ".json"); sidecar << artifact.sidecar_json; assert(sidecar.good()); }
  target.runtime_abi = artifact.identity.runtime_abi;
  target.extension_abi = artifact.identity.extension_abi;
  target.language_revision = artifact.identity.language_revision;
  target.language_profile = artifact.identity.language_profile;
  auto input = ImportOf(path, artifact.identity);
  std::vector<InterfaceContractDiagnostic> diagnostics;
  assert(!InterfaceImportSession::Prepare({input}, target, diagnostics));
  assert(diagnostics.size() == 1 && diagnostics.front().code == "O3IFC139");
  diagnostics.clear();
  AppendInterfaceTargetArguments(context.getTargetInfo(), target.ast_arguments);
  assert(InterfaceImportSession::Prepare({input}, target, diagnostics) && diagnostics.empty());
  fs::remove_all(root);
}

void TestAdmissionDiagnosticsUseInvocationFileSystem() {
  const auto root = fs::temp_directory_path() / "objc3-admission-diagnostic-vfs";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto interface_path = root / "provider.objc3i";
  auto provider = EmitModule(root / "provider.m", interface_path, "diagnostics.VFS",
      "typedef struct DiagnosticValue { int value; } DiagnosticValue;");
  assert(provider.success && provider.interface_artifact);
  const auto mappings = root / "warning-mappings.txt";
  { std::ofstream stream(mappings); stream << "[unused-variable]\nsrc:*\n"; }
  auto consumer = ModuleRequest(root / "consumer.m", "",
      "int use(DiagnosticValue value) { int unused_local; return value.value; }");
  consumer.emit_semantic_interface = false;
  consumer.imported_interfaces = {ImportOf(interface_path, provider.interface_artifact->identity)};
  consumer.arguments.push_back("-Wunused-variable");
  // Reading this file during target admission used to dereference a null VFS,
  // before the real frontend instance was constructed. Repeat after a rejected
  // consumer to defend session and diagnostic-client ownership during recovery.
  consumer.arguments.push_back("--warning-suppression-mappings=" + mappings.string());
  for (int attempt = 0; attempt != 2; ++attempt) {
    auto accepted = Compile(consumer);
    assert(accepted.success);
    for (const auto &diagnostic : accepted.diagnostics)
      assert(diagnostic.message.find("unused variable") == std::string::npos);
    auto rejected = consumer;
    rejected.source_text = "int broken(DiagnosticValue value) { return missing_identifier; }";
    assert(!Compile(rejected).success);
  }
  fs::remove_all(root);
}

void TestPreparedImportBudgets() {
  const auto root = fs::temp_directory_path() / "objc3-prepared-import-budgets";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto path_a = root / "a.objc3i", path_b = root / "b.objc3i";
  auto a = EmitModule(root / "a.m", path_a, "budget.A", "typedef struct BudgetValue { int value; } BudgetValue;");
  assert(a.success && a.interface_artifact);
  const auto input_a = ImportOf(path_a, a.interface_artifact->identity);
  auto b = EmitModule(root / "b.m", path_b, "budget.B", "BudgetValue echo(BudgetValue value);", {input_a});
  assert(b.success && b.interface_artifact);
  const std::vector<InterfaceImportInput> inputs = {input_a, ImportOf(path_b, b.interface_artifact->identity)};
  InterfaceImportTarget target;
  const auto &id = a.interface_artifact->identity;
  target.target_triple = id.target_triple;
  target.runtime_abi = id.runtime_abi;
  target.extension_abi = id.extension_abi;
  target.language_revision = id.language_revision;
  target.language_profile = id.language_profile;
  target.objc = target.objc3 = true;
  target.objc_runtime = "gnustep-2.2";
  target.ast_arguments = BuildInterfaceASTArguments(test::NativeToolArguments({}), "objective-c", "c17", target);
  std::vector<InterfaceContractDiagnostic> diagnostics;
  auto prepared = InterfaceImportSession::Prepare(inputs, target, diagnostics);
  for (const auto &d : diagnostics) std::fprintf(stderr, "%s: %s\n", d.code.c_str(), d.message.c_str());
  assert(prepared && diagnostics.empty());
  const auto usage = prepared->GetResourceUsage();
  assert(usage.selected_modules == 2 && usage.dependency_edges == 1);
  assert(usage.parser_input_bytes > 0 && usage.parser_declarations > 0);
  using Field = std::uint64_t InterfaceResourceLimits::*;
  for (auto [field, exact] : std::vector<std::pair<Field, std::uint64_t>>{
      {&InterfaceResourceLimits::read_bytes, usage.read_bytes},
      {&InterfaceResourceLimits::selected_bytes, usage.selected_bytes},
      {&InterfaceResourceLimits::decoded_declarations, usage.decoded_declarations},
      {&InterfaceResourceLimits::selected_declarations, usage.selected_declarations},
      {&InterfaceResourceLimits::selected_modules, usage.selected_modules},
      {&InterfaceResourceLimits::dependency_edges, usage.dependency_edges},
      {&InterfaceResourceLimits::parser_input_bytes, usage.parser_input_bytes},
      {&InterfaceResourceLimits::parser_declarations, usage.parser_declarations}}) {
    assert(exact > 0);
    auto policy = target;
    policy.resource_limits.*field = exact;
    diagnostics.clear();
    assert(InterfaceImportSession::Prepare(inputs, policy, diagnostics) && diagnostics.empty());
    policy.resource_limits.*field = exact - 1;
    diagnostics.clear();
    assert(!InterfaceImportSession::Prepare(inputs, policy, diagnostics));
    assert(std::any_of(diagnostics.begin(), diagnostics.end(),
        [](const auto &d) { return d.code == kInterfaceResourceDiagnostic; }));
  }
  // Resolving a lock does not authorize subsequent byte changes. Preparation
  // must fail before any declarations can enter the consumer AST.
  std::ofstream(path_a, std::ios::app) << "\n// changed after resolution\n";
  diagnostics.clear();
  assert(!InterfaceImportSession::Prepare(inputs, target, diagnostics));
  assert(!diagnostics.empty());
  fs::remove_all(root);
}

void TestPrimitiveABIProfilesRejectMismatchedConsumers() {
  const auto root = fs::temp_directory_path() / "objc3-primitive-abi-import-test";
  fs::remove_all(root);
  fs::create_directories(root);
  const std::pair<const char *, const char *> variants[] = {
      {"-funsigned-char", "-fsigned-char"}, {"-fshort-wchar", nullptr},
      {"-fshort-enums", nullptr}, {"-fpack-struct=1", nullptr},
      {test::NativeFeatureEnabled, test::NativeFeatureDisabled}};
  for (const auto &[flag, baseline] : variants) {
    const auto path = root / "provider.objc3i";
    auto provider = ModuleRequest(root / "provider.m", "fixture.abi",
                                  "char byte_value(void); extern int counter;");
    provider.arguments.push_back(flag);
    provider.interface_output_path = path.string();
    auto emitted = Compile(provider);
    test::ReportFailure(emitted);
    assert(emitted.success && emitted.interface_artifact);
    auto consumer = ModuleRequest(root / "consumer.m", "",
                                  "int use(void) { return byte_value() + counter; }");
    consumer.emit_semantic_interface = false;
    consumer.emit = EmitKind::LLVM;
    consumer.output_path = (root / "consumer.ll").string();
    for (const auto route : {0, 1, 2}) {
      auto request = consumer;
      if (route == 0) {
        request.imported_interfaces = {ImportOf(path, emitted.interface_artifact->identity)};
      } else {
        InterfaceModuleRequest import;
        import.canonical_name = emitted.interface_artifact->identity.canonical_name;
        import.locked_identity = emitted.interface_artifact->identity;
        import.initially_visible = route == 1;
        request.interface_search_paths = {root.string()};
        request.module_imports = {std::move(import)};
        request.source_directed_imports = route == 2;
        if (request.source_directed_imports) request.source_text->insert(0, "@import fixture.abi;\n");
      }
      fs::remove(request.output_path);
      if (baseline) request.arguments.push_back(baseline);
      auto rejected = Compile(request);
      assert(!rejected.success && rejected.imported_declarations.empty() && !fs::exists(request.output_path));
      assert(std::any_of(rejected.interface_import_diagnostics.begin(),
                         rejected.interface_import_diagnostics.end(),
                         [](const auto &d) { return d.code == "O3IFC135"; }));
      if (baseline) request.arguments.back() = flag;
      else request.arguments.push_back(flag);
      auto admitted = Compile(request);
      test::ReportFailure(admitted);
      assert(admitted.success && HasImported(admitted, "byte_value") && fs::file_size(request.output_path) > 0);
    }
  }
  fs::remove_all(root);
}

void TestLinkedWCharInterfaceABI() {
  const auto root = fs::temp_directory_path() / "objc3-linked-wchar-abi";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto path = root / "Wide.objc3i";
  const auto provider_object = (root / "provider.o").string();
  const auto consumer_object = (root / "consumer.o").string();
  const auto executable = (root / "wchar-abi").string();
  const auto runtime_directory = fs::path(OBJC3_INTERFACE_TEST_OBJC_LIBRARY).parent_path();
  const std::string rpath = "-Wl,-rpath," + runtime_directory.string();
  for (const bool objc : {false, true}) {
    auto provider = ModuleRequest(root / (objc ? "provider.mm" : "provider.cpp"), "test.Wide",
        "extern \"C\" unsigned second(const wchar_t *values) { return values[1] + sizeof(wchar_t); }");
    provider.language = objc ? BaseLanguage::ObjectiveCxx : BaseLanguage::Cxx;
    provider.objc3 = objc;
    if (!objc) provider.objc_runtime.clear();
    provider.arguments = {"-std=c++20"};
    provider.emit = EmitKind::Object;
    provider.output_path = provider_object;
    provider.interface_output_path = path.string();
    auto publish = [&](bool short_wchar) {
      auto request = provider;
      if (short_wchar) request.arguments.push_back("-fshort-wchar");
      const auto result = Compile(request);
      test::ReportFailure(result);
      assert(result.success && result.interface_artifact);
      return result.interface_artifact->identity;
    };
    auto compile = [&](const InterfaceModuleIdentity &identity, bool short_wchar) {
      auto consumer = provider;
      consumer.input_path = (root / (objc ? "consumer.mm" : "consumer.cpp")).string();
      consumer.module_name.clear();
      consumer.package_identity.clear();
      consumer.emit_semantic_interface = false;
      consumer.interface_output_path.clear();
      consumer.output_path = consumer_object;
      consumer.source_text = "int main(void) { const wchar_t values[] = {12, 40}; "
          "return second(values) != 40 + sizeof(wchar_t); }";
      if (short_wchar) consumer.arguments.push_back("-fshort-wchar");
      consumer.imported_interfaces = {ImportOf(path, identity)};
      fs::remove(consumer_object);
      return Compile(consumer);
    };
    auto rejects = [&](const CompileResult &result, const char *code) {
      assert(!result.success && result.imported_declarations.empty() && !fs::exists(consumer_object));
      assert(std::ranges::any_of(result.interface_import_diagnostics, [&](const auto &diagnostic) {
        return diagnostic.code == code;
      }));
    };
    auto run_matching = [&](const InterfaceModuleIdentity &identity, bool short_wchar) {
      const auto result = compile(identity, short_wchar);
      test::ReportFailure(result);
      assert(result.success && HasImported(result, "second"));
      const auto &driver = result.compiler_driver_path;
      std::vector<llvm::StringRef> link = {driver, provider_object, consumer_object, "-o", executable};
      if (objc) link.insert(link.end(), {OBJC3_INTERFACE_TEST_OBJC_LIBRARY, rpath});
      assert(llvm::sys::ExecuteAndWait(driver, link) == 0);
      assert(llvm::sys::ExecuteAndWait(executable, {executable}) == 0);
    };
    const auto regular = publish(false);
    rejects(compile(regular, true), "O3IFC135");
    run_matching(regular, false);
    const auto short_wchar = publish(true);
    assert(short_wchar.semantic_fingerprint != regular.semantic_fingerprint);
    rejects(compile(regular, false), "O3IFC134");
    rejects(compile(short_wchar, false), "O3IFC135");
    run_matching(short_wchar, true);
  }
  fs::remove_all(root);
}

void TestThreeModuleSemanticLookupAndIdentity() {
  const auto root = fs::temp_directory_path() / "objc3-interface-import-test";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto a_path = root / "a.objc3i";
  const auto b_path = root / "b.objc3i";

  auto a = EmitModule(root / "a.m", a_path, "test.provider_a",
                      "typedef struct ErrorA { int code; } ErrorA; "
                      "typedef Optional(int) MaybeInt; "
                      "typedef Result(int, ErrorA) IntResult; "
                      "int provider(void) throws(ErrorA);");
  assert(a.success && a.interface_artifact && a.interface_artifact->success);
  assert(a.interface_artifact->source_bytes.find("Optional") !=
         std::string::npos);
  assert(a.interface_artifact->sidecar_json.find("canonical-function-effects.v1") != std::string::npos);
  assert(a.interface_artifact->sidecar_json.find("native-carrier-types.v1") != std::string::npos);

  auto b = EmitModule(root / "b.m", b_path, "test.provider_b",
      "int relay(void) { return 17; }",
      {ImportOf(a_path, a.interface_artifact->identity)});
  assert(b.success && b.interface_artifact && b.interface_artifact->success);
  assert(b.interface_artifact->sidecar_json.find("test.provider_a") != std::string::npos);
  assert(b.resolved_interface_dependencies.size() == 1);
  assert(b.resolved_interface_dependencies.front().module.canonical_name ==
         "test.provider_a");

  auto consumer = ModuleRequest(root / "consumer.m", "",
                                "int consume(void) throws(ErrorA) { "
                                "  MaybeInt zero = Some(int, 0); "
                                "  IntResult value = Ok(int, ErrorA, 0); "
                                "  return relay() + tryValue(provider()) + "
                                "         hasValue(zero) + isOk(value); "
                                "}");
  consumer.emit_semantic_interface = false;
  consumer.interface_output_path.clear();
  consumer.imported_interfaces = {
      ImportOf(a_path, a.interface_artifact->identity),
      ImportOf(b_path, b.interface_artifact->identity)};
  auto c = Compile(consumer);
  assert(c.success && c.imported_declarations.size() >= 6);
  assert(HasImported(c, "provider") && HasImported(c, "relay"));
  assert(c.interface_dependency_order.size() == 2);
  assert(c.interface_dependency_order[0] == "test.provider_a");
  assert(c.interface_dependency_order[1] == "test.provider_b");
  assert(c.resolved_interface_dependencies.size() == 2);
  assert(c.resolved_interface_dependencies[0].module.canonical_name ==
         "test.provider_a");
  assert(c.resolved_interface_dependencies[1].module.canonical_name ==
         "test.provider_b");
  bool saw_typed_effect = false, saw_optional = false, saw_result = false;
  for (const auto &decl : c.imported_declarations) {
    if (decl.qualified_name == "provider") {
      saw_typed_effect = decl.effects.is_throwing &&
          decl.effects.throws_kind == "typed" &&
          decl.effects.error_type_identity.find("ErrorA") != std::string::npos;
    }
    if (decl.qualified_name == "MaybeInt")
      saw_optional =
          decl.canonical_type_identity.find("Optional") != std::string::npos;
    if (decl.qualified_name == "IntResult")
      saw_result =
          decl.canonical_type_identity.find("Result") != std::string::npos;
  }
  assert(saw_typed_effect && saw_optional && saw_result);
  fs::remove_all(root);
}

void TestCarrierPayloadNullabilityRejectsStaleLocks() {
  const auto root = fs::temp_directory_path() / "objc3-carrier-nullability-lock-test";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto path = root / "provider.objc3i";
  for (const std::string shape : {
      "Optional(int * QUAL) value(void);\n",
      "Result(int * QUAL, int) value(void);\n",
      "Result(int, Optional(int * QUAL)) value(void);\n",
      "Optional(Result(Optional(int * QUAL), int)) value(void);\n"}) {
    auto before = shape, after = shape;
    before.replace(before.find("QUAL"), 4, "_Nullable");
    after.replace(after.find("QUAL"), 4, "_Nonnull");
    auto old = EmitModule(root / "provider.m", path, "test.nullability", before);
    auto current = EmitModule(root / "provider.m", path, "test.nullability", after);
    assert(old.success && current.success && old.interface_artifact && current.interface_artifact);
    assert(old.interface_artifact->identity.semantic_fingerprint !=
           current.interface_artifact->identity.semantic_fingerprint);
    auto consumer = ModuleRequest(root / "consumer.m", "", "int use(void) { return 0; }\n");
    consumer.emit_semantic_interface = false;
    consumer.imported_interfaces = {ImportOf(path, old.interface_artifact->identity)};
    auto stale = Compile(consumer);
    assert(!stale.success && stale.imported_declarations.empty());
    assert(std::any_of(stale.interface_import_diagnostics.begin(),
        stale.interface_import_diagnostics.end(), [](const auto &diagnostic) {
          return diagnostic.code == "O3IFC134";
        }));
    consumer.imported_interfaces = {ImportOf(path, current.interface_artifact->identity)};
    auto fresh = Compile(consumer);
    assert(fresh.success && HasImported(fresh, "value"));
  }
  fs::remove_all(root);
}

void TestSourceFreeObjectiveCContractLocks() {
  const auto root = fs::temp_directory_path() / "objc3-objective-c-contract-locks";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto path = root / "Provider.objc3i";
  const std::string declarations = R"objc(
__attribute__((objc_root_class)) @interface Root @end
@protocol P @end
@protocol Q @end
)objc";
  struct Witness {
    std::string before;
    std::string after;
    const char *consumer;
    const char *selector = nullptr;
  };
  const Witness witnesses[] = {
      {"extern int counter;", "extern _Thread_local int counter;",
       "int use(void) { return ++counter; }"},
      {"@interface Widget : Root\n- (int * _Nonnull)pointer;\n@end",
       "@interface Widget : Root\n- (int * _Nullable)pointer;\n@end",
       "int use(Widget *widget) { return [widget pointer] != 0; }"},
      {"@interface Widget : Root @end\n@interface Widget (Extra) <Q> @end",
       "@interface Widget : Root @end\n@interface Widget (Extra) <P> @end",
       "id<P> use(Widget *widget) { return widget; }"},
      {"@interface Widget : Root { @public unsigned flag : 1; } @end",
       "@interface Widget : Root { @public unsigned flag : 2; } @end",
       "unsigned use(Widget *widget) { return widget->flag; }"},
      {"@interface Widget : Root\n- (int)first; - (int)second;\n"
       "@property(nonatomic, readonly, getter=first) int value;\n@end",
       "@interface Widget : Root\n- (int)first; - (int)second;\n"
       "@property(nonatomic, readonly, getter=second) int value;\n@end",
       "int use(Widget *widget) { return widget.value; }", ".objc_selector_second_"},
      {"@interface Widget : Root\n- (void)first:(int)value; - (void)second:(int)value;\n"
       "@property(nonatomic, setter=first:) int value;\n@end",
       "@interface Widget : Root\n- (void)first:(int)value; - (void)second:(int)value;\n"
       "@property(nonatomic, setter=second:) int value;\n@end",
       "void use(Widget *widget) { widget.value = 42; }", ".objc_selector_second:"}};
  for (const bool cxx : {false, true}) {
    auto provider = ModuleRequest(root / (cxx ? "provider.mm" : "provider.m"),
                                  "test.Provider", "");
    provider.language = cxx ? BaseLanguage::ObjectiveCxx : BaseLanguage::ObjectiveC;
    provider.arguments = {cxx ? "-std=c++20" : "-std=c17", "-Werror=incompatible-pointer-types"};
    provider.interface_output_path = path.string();
    for (const auto &witness : witnesses) {
      provider.source_text = declarations + witness.before;
      const auto original = Compile(provider);
      test::ReportFailure(original);
      assert(original.success && original.interface_artifact);
      provider.source_text = declarations + witness.after;
      const auto current = Compile(provider);
      test::ReportFailure(current);
      assert(current.success && current.interface_artifact);
      assert(original.interface_artifact->identity.semantic_fingerprint !=
             current.interface_artifact->identity.semantic_fingerprint);
      for (const bool directed : {false, true}) {
        auto client = provider;
        client.input_path = (root / (cxx ? "consumer.mm" : "consumer.m")).string();
        client.emit_semantic_interface = false;
        client.module_name.clear();
        client.package_identity.clear();
        client.interface_output_path.clear();
        client.source_text = witness.consumer;
        client.emit = EmitKind::LLVM;
        client.output_path = (root / "consumer.ll").string();
        fs::remove(client.output_path);
        if (directed) {
          client.source_text->insert(0, "@import test.Provider;\n");
          client.source_directed_imports = true;
          client.interface_search_paths = {root.string()};
        }
        auto use = [&](const InterfaceModuleIdentity &identity) {
          if (directed) {
            InterfaceModuleRequest import;
            import.canonical_name = identity.canonical_name;
            import.locked_identity = identity;
            import.initially_visible = false;
            client.module_imports = {std::move(import)};
          } else {
            client.imported_interfaces = {ImportOf(path, identity)};
          }
          return Compile(client);
        };
        const auto stale = use(original.interface_artifact->identity);
        assert(!stale.success && stale.imported_declarations.empty() && !fs::exists(client.output_path));
        assert(std::ranges::any_of(stale.interface_import_diagnostics, [](const auto &diagnostic) {
          return diagnostic.code == "O3IFC134";
        }));
        const auto fresh = use(current.interface_artifact->identity);
        test::ReportFailure(fresh);
        assert(fresh.success && fs::file_size(client.output_path) > 0);
        if (witness.selector) {
          std::ifstream output(client.output_path);
          const std::string ir((std::istreambuf_iterator<char>(output)), {});
          assert(ir.find(witness.selector) != std::string::npos);
        }
      }
    }
  }
  fs::remove_all(root);
}

void TestImportedObjectiveCContractDiagnostics() {
  const auto root = fs::temp_directory_path() / "objc3-imported-contract-diagnostics";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto path = root / "Contract.objc3i";
  for (const bool cxx : {false, true}) {
    auto provider = ModuleRequest(root / (cxx ? "provider.mm" : "provider.m"), "test.Contract", "");
    provider.language = cxx ? BaseLanguage::ObjectiveCxx : BaseLanguage::ObjectiveC;
    provider.arguments = {cxx ? "-std=c++20" : "-std=c17"};
    provider.interface_output_path = path.string();
    auto consumer = provider;
    consumer.input_path = (root / (cxx ? "consumer.mm" : "consumer.m")).string();
    consumer.module_name.clear();
    consumer.package_identity.clear();
    consumer.emit_semantic_interface = false;
    consumer.interface_output_path.clear();
    consumer.arguments.insert(consumer.arguments.end(), {"-Werror=nullable-to-nonnull-conversion",
                                                           "-Werror=objc-protocol-property-synthesis"});
    const auto use = [&](const InterfaceModuleIdentity &identity, const char *source) {
      consumer.imported_interfaces = {ImportOf(path, identity)};
      consumer.source_text = source;
      return Compile(consumer);
    };
    for (const bool reject : {false, true}) {
      provider.source_text = std::string("__attribute__((objc_root_class)) @interface Widget\n") +
          "- (int * " + (reject ? "_Nullable" : "_Nonnull") + ")pointer;\n@end\n" +
          "@protocol Reading\n" + (reject ? "@required" : "@optional") +
          "\n@property(nonatomic, readonly) int value;\n@end\n";
      const auto published = Compile(provider);
      test::ReportFailure(published);
      assert(published.success && published.interface_artifact);
      const auto &identity = published.interface_artifact->identity;
      const auto nullable = use(identity, "void require_pointer(int * _Nonnull);\n"
          "void use(Widget *widget) { require_pointer([widget pointer]); }\n");
      const auto required = use(identity, "@interface Reader : Widget <Reading> @end\n"
          "@implementation Reader @end\n");
      assert(nullable.success == !reject && required.success == !reject);
      if (reject) {
        assert(nullable.interface_import_diagnostics.empty() && required.interface_import_diagnostics.empty());
        assert(std::ranges::any_of(nullable.diagnostics, [](const auto &diagnostic) {
          return diagnostic.message.find("conversion from nullable pointer") != std::string::npos;
        }));
        assert(std::ranges::any_of(required.diagnostics, [](const auto &diagnostic) {
          return diagnostic.message.find("will not synthesize property 'value'") != std::string::npos;
        }));
      }
    }
  }
  fs::remove_all(root);
}

void TestInterfaceThreadStorageExecution() {
  const auto root = fs::temp_directory_path() / "objc3-interface-thread-storage-execution";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto interface_path = root / "ThreadStorage.objc3i";
  const auto provider_object = (root / "provider.o").string();
  const auto consumer_object = (root / "consumer.o").string();
  const auto executable = (root / "thread-storage").string();
  const auto runtime_path = fs::path(OBJC3_INTERFACE_TEST_OBJC_LIBRARY);
  const std::string rpath = "-Wl,-rpath," + runtime_path.parent_path().string();
  for (const bool objc : {false, true}) {
    for (const bool tls : {false, true}) {
      auto provider = ModuleRequest(root / (objc ? "provider.m" : "provider.c"),
                                    "test.ThreadStorage", "");
      provider.language = objc ? BaseLanguage::ObjectiveC : BaseLanguage::C;
      provider.objc3 = objc;
      if (!objc) provider.objc_runtime.clear();
      provider.arguments.insert(provider.arguments.end(), {"-funsigned-char", "-pthread"});
      provider.source_text = std::string(tls ? "_Thread_local " : "") +
          "int counter = 10;\nchar api_byte(void) { return (char)255; }";
      provider.emit = EmitKind::Object;
      provider.output_path = provider_object;
      provider.interface_output_path = interface_path.string();
      const auto published = Compile(provider);
      test::ReportFailure(published);
      assert(published.success && published.interface_artifact);

      auto consumer = provider;
      consumer.input_path = (root / (objc ? "consumer.m" : "consumer.c")).string();
      consumer.module_name.clear();
      consumer.package_identity.clear();
      consumer.emit_semantic_interface = false;
      consumer.interface_output_path.clear();
      consumer.output_path = consumer_object;
      consumer.imported_interfaces = {ImportOf(interface_path, published.interface_artifact->identity)};
      consumer.source_text = std::string(tls ? "#define THREAD_LOCAL 1\n" : "#define THREAD_LOCAL 0\n") + R"c(
#include <pthread.h>
static void *worker(void *unused) {
  (void)unused;
  if (counter != (THREAD_LOCAL ? 10 : 11)) return &counter;
  counter = 39;
  return 0;
}
int main(void) {
  if (counter != 10 || api_byte() != 255) return 1;
  counter = 11;
  pthread_t thread;
  void *status;
  if (pthread_create(&thread, 0, worker, 0) || pthread_join(thread, &status) || status) return 2;
  return counter != (THREAD_LOCAL ? 11 : 39);
}
)c";
      const auto imported = Compile(consumer);
      test::ReportFailure(imported);
      assert(imported.success && HasImported(imported, "counter"));
      const auto &driver = imported.compiler_driver_path;
      std::vector<llvm::StringRef> link = {driver, "-pthread", provider_object, consumer_object, "-o", executable};
      if (objc) link.insert(link.end(), {OBJC3_INTERFACE_TEST_OBJC_LIBRARY, rpath});
      assert(llvm::sys::ExecuteAndWait(driver, link) == 0);
      assert(llvm::sys::ExecuteAndWait(executable, {executable}) == 0);
    }
  }
  fs::remove_all(root);
}

void TestInterfaceThreadStorageReexportLocks() {
  const auto root = fs::temp_directory_path() / "objc3-thread-storage-reexports";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto leaf_path = root / "Storage.objc3i";
  const auto relay_path = root / "Relay.objc3i";
  auto rejects_stale_lock = [](const CompileResult &result) {
    assert(!result.success && result.imported_declarations.empty());
    assert(std::ranges::any_of(result.interface_import_diagnostics, [](const auto &diagnostic) {
      return diagnostic.code == "O3IFC134";
    }));
  };
  for (const bool objc : {false, true}) {
    auto leaf = ModuleRequest(root / (objc ? "leaf.m" : "leaf.c"), "test.Storage", "");
    leaf.language = objc ? BaseLanguage::ObjectiveC : BaseLanguage::C;
    leaf.objc3 = objc;
    if (!objc) leaf.objc_runtime.clear();
    leaf.interface_output_path = leaf_path.string();
    auto emit_leaf = [&](const char *storage) {
      leaf.source_text = storage;
      const auto result = Compile(leaf);
      test::ReportFailure(result);
      assert(result.success && result.interface_artifact);
      return result.interface_artifact->identity;
    };
    auto emit_relay = [&](const InterfaceModuleIdentity &identity) {
      auto relay = leaf;
      relay.module_name = "test.Relay";
      relay.source_text = "int value(void);";
      relay.interface_output_path = relay_path.string();
      auto edge = ImportOf(leaf_path, identity);
      edge.reexported = true;
      relay.imported_interfaces = {std::move(edge)};
      const auto result = Compile(relay);
      test::ReportFailure(result);
      assert(result.success && result.interface_artifact);
      assert(result.resolved_interface_dependencies.size() == 1);
      const auto &dependency = result.resolved_interface_dependencies.front();
      assert(dependency.public_import && dependency.reexported);
      assert(dependency.module.semantic_fingerprint == identity.semantic_fingerprint);
      return result.interface_artifact->identity;
    };
    auto consumer = leaf;
    consumer.module_name.clear();
    consumer.package_identity.clear();
    consumer.emit_semantic_interface = false;
    consumer.interface_output_path.clear();
    consumer.interface_search_paths = {root.string()};
    consumer.source_text = "int use(void) { return ++counter; }";
    auto through_relay = [&](const InterfaceModuleIdentity &identity, bool directed) {
      auto request = consumer;
      request.source_directed_imports = directed;
      if (directed) request.source_text->insert(0, "@import test.Relay;\n");
      InterfaceModuleRequest locked;
      locked.canonical_name = identity.canonical_name;
      locked.locked_identity = identity;
      locked.initially_visible = !directed;
      request.module_imports = {std::move(locked)};
      return Compile(request);
    };
    const auto ordinary = emit_leaf("extern int counter;");
    const auto ordinary_relay = emit_relay(ordinary);
    assert(through_relay(ordinary_relay, false).success);
    const auto tls = emit_leaf("extern _Thread_local int counter;");
    assert(tls.semantic_fingerprint != ordinary.semantic_fingerprint);
    std::ifstream source_file(leaf_path);
    std::ifstream sidecar_file(leaf_path.string() + ".json");
    const std::string source((std::istreambuf_iterator<char>(source_file)), {});
    const std::string json((std::istreambuf_iterator<char>(sidecar_file)), {});
    const auto semantics = SupportedSemanticInterfaceCapabilities();
    auto decoded = DecodeSemanticInterfaceSidecar(json, source, semantics);
    assert(decoded);
    assert(std::erase(decoded->required_semantics, "objc3.native-ownership-contracts.v1") == 1);
    auto incomplete = EncodeSemanticInterfaceSidecar(*decoded, semantics);
    assert(!incomplete);
    llvm::consumeError(incomplete.takeError());
    rejects_stale_lock(through_relay(ordinary_relay, false));
    if (objc) rejects_stale_lock(through_relay(ordinary_relay, true));
    const auto tls_relay = emit_relay(tls);
    assert(tls_relay.semantic_fingerprint != ordinary_relay.semantic_fingerprint);
    for (const bool directed : {false, true}) {
      if (directed && !objc) continue;
      const auto admitted = through_relay(tls_relay, directed);
      test::ReportFailure(admitted);
      assert(admitted.success && HasImported(admitted, "counter"));
    }
    assert(emit_leaf("extern int counter;").semantic_fingerprint == ordinary.semantic_fingerprint);
    rejects_stale_lock(through_relay(tls_relay, false));
    if (objc) rejects_stale_lock(through_relay(tls_relay, true));
    consumer.interface_search_paths.clear();
    consumer.imported_interfaces = {ImportOf(leaf_path, tls)};
    rejects_stale_lock(Compile(consumer));
  }
  fs::remove_all(root);
}

void TestLinkedObjectiveCIvarWidths() {
  const auto root = fs::temp_directory_path() / "objc3-linked-ivar-widths";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto interface_path = root / "Bits.objc3i";
  const auto provider_object = (root / "provider.o").string();
  const auto consumer_object = (root / "consumer.o").string();
  const auto executable = (root / "ivar-widths").string();
  const auto runtime_directory = fs::path(OBJC3_INTERFACE_TEST_OBJC_LIBRARY).parent_path();
  const std::string rpath = "-Wl,-rpath," + runtime_directory.string();
  for (const bool cxx : {false, true}) {
    auto provider = ModuleRequest(root / (cxx ? "provider.mm" : "provider.m"), "test.Bits", "");
    provider.language = cxx ? BaseLanguage::ObjectiveCxx : BaseLanguage::ObjectiveC;
    provider.arguments = {cxx ? "-std=c++20" : "-std=c17"};
    provider.emit = EmitKind::Object;
    provider.output_path = provider_object;
    provider.interface_output_path = interface_path.string();
    auto publish = [&](unsigned width) {
      provider.source_text = "#define FIRST_WIDTH " + std::to_string(width) + R"objc(
#ifdef __cplusplus
extern "C" {
#endif
extern id class_createInstance(Class, __SIZE_TYPE__);
extern Class objc_getClass(const char *);
extern id object_dispose(id);
#ifdef __cplusplus
}
#endif
__attribute__((objc_root_class))
@interface Bits {
@private Class isa;
@public
  unsigned flag : FIRST_WIDTH;
  unsigned neighbor : 3;
  unsigned tail : 4;
}
@end
@implementation Bits
@end
Bits *make_bits(void) {
  Bits *bits = (Bits *)class_createInstance(objc_getClass("Bits"), 0);
  if (bits) {
    bits->flag = (1u << FIRST_WIDTH) - 1;
    bits->neighbor = 5;
    bits->tail = 10;
  }
  return bits;
}
int check_bits(Bits *bits) {
  return bits->flag == 0 && bits->neighbor == 5 && bits->tail == 8;
}
void free_bits(Bits *bits) { object_dispose(bits); }
)objc";
      const auto result = Compile(provider);
      test::ReportFailure(result);
      assert(result.success && result.interface_artifact);
      return result.interface_artifact->identity;
    };
    auto publish_reexport = [&](const InterfaceModuleIdentity &identity) {
      auto relay = provider;
      relay.module_name = "test.Layout";
      relay.source_text = "int layout_version(void);";
      relay.emit = EmitKind::Syntax;
      relay.output_path.clear();
      relay.interface_output_path = (root / "Layout.objc3i").string();
      auto edge = ImportOf(interface_path, identity);
      edge.reexported = true;
      relay.imported_interfaces = {std::move(edge)};
      const auto result = Compile(relay);
      test::ReportFailure(result);
      assert(result.success && result.interface_artifact);
      assert(result.resolved_interface_dependencies.size() == 1);
      assert(result.resolved_interface_dependencies.front().module.semantic_fingerprint == identity.semantic_fingerprint);
      return result.interface_artifact->identity;
    };
    auto consumer = provider;
    consumer.input_path = (root / (cxx ? "consumer.mm" : "consumer.m")).string();
    consumer.module_name.clear();
    consumer.package_identity.clear();
    consumer.emit_semantic_interface = false;
    consumer.interface_output_path.clear();
    consumer.output_path = consumer_object;
    auto compile = [&](const InterfaceModuleIdentity &identity, unsigned width, bool search) {
      auto request = consumer;
      request.source_text = "#define FIRST_WIDTH " + std::to_string(width) + R"objc(
int main(void) {
  Bits *bits = make_bits();
  if (!bits) return 1;
  int before = bits->flag == (1u << FIRST_WIDTH) - 1 && bits->neighbor == 5 && bits->tail == 10;
  bits->flag = 0;
  bits->tail = 8;
  int after = check_bits(bits);
  free_bits(bits);
  return !(before && after);
}
)objc";
      if (search) {
        InterfaceModuleRequest locked;
        locked.canonical_name = identity.canonical_name;
        locked.locked_identity = identity;
        request.module_imports = {std::move(locked)};
        request.interface_search_paths = {root.string()};
      } else {
        request.imported_interfaces = {ImportOf(interface_path, identity)};
      }
      fs::remove(request.output_path);
      return Compile(request);
    };
    auto run_matching = [&](const InterfaceModuleIdentity &identity, unsigned width, bool search) {
      const auto result = compile(identity, width, search);
      test::ReportFailure(result);
      assert(result.success && HasImported(result, "Bits"));
      const auto &driver = result.compiler_driver_path;
      const std::vector<llvm::StringRef> link = {driver, provider_object, consumer_object,
          OBJC3_INTERFACE_TEST_OBJC_LIBRARY, rpath, "-o", executable};
      assert(llvm::sys::ExecuteAndWait(driver, link) == 0);
      assert(llvm::sys::ExecuteAndWait(executable, {executable}) == 0);
    };
    const auto narrow = publish(1);
    const auto narrow_closure = publish_reexport(narrow);
    run_matching(narrow, 1, false);
    const auto wide = publish(2);
    assert(wide.semantic_fingerprint != narrow.semantic_fingerprint);
    for (const auto &[identity, search] : {std::pair{&narrow, false}, std::pair{&narrow, true},
                                          std::pair{&narrow_closure, true}}) {
      const auto stale = compile(*identity, 1, search);
      assert(!stale.success && stale.imported_declarations.empty() && !fs::exists(consumer_object));
      assert(std::ranges::any_of(stale.interface_import_diagnostics, [](const auto &diagnostic) {
        return diagnostic.code == "O3IFC134";
      }));
    }
    const auto wide_closure = publish_reexport(wide);
    assert(wide_closure.semantic_fingerprint != narrow_closure.semantic_fingerprint);
    run_matching(wide_closure, 2, true);
  }
  fs::remove_all(root);
}

void TestBadLockAndMissingTransitiveArtifactFailBeforeImport() {
  const auto root = fs::temp_directory_path() / "objc3-interface-import-invalid-test";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto a_path = root / "a.objc3i";
  const auto b_path = root / "b.objc3i";
  auto a = EmitModule(root / "a.m", a_path, "test.locked_a", "int a(void);");
  assert(a.success && a.interface_artifact);
  auto b = EmitModule(root / "b.m", b_path, "test.locked_b", "int b(void);",
      {ImportOf(a_path, a.interface_artifact->identity)});
  assert(b.success && b.interface_artifact);

  auto missing = ModuleRequest(root / "missing.m", "", "int use_b(void) { return b(); }");
  missing.emit_semantic_interface = false;
  missing.imported_interfaces = {ImportOf(b_path, b.interface_artifact->identity)};
  auto missing_result = Compile(missing);
  assert(!missing_result.success);
  bool missing_dependency = false;
  for (const auto &d : missing_result.interface_import_diagnostics)
    missing_dependency |= d.code == "O3IFC023";
  assert(missing_dependency);

  auto stale = ImportOf(a_path, a.interface_artifact->identity);
  stale.locked_identity.package_identity = "wrong-package";
  auto wrong_lock = ModuleRequest(root / "wrong.m", "", "int use_a(void) { return a(); }");
  wrong_lock.emit_semantic_interface = false;
  wrong_lock.imported_interfaces = {stale};
  auto wrong_result = Compile(wrong_lock);
  assert(!wrong_result.success);
  bool lock_diagnostic = false;
  for (const auto &d : wrong_result.interface_import_diagnostics)
    lock_diagnostic |= d.code == "O3IFC134";
  assert(lock_diagnostic);
  fs::remove_all(root);
}

void TestDuplicateLookupNamesAreRejected() {
  const auto root = fs::temp_directory_path() / "objc3-interface-import-ambiguity-test";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto a_path = root / "a.objc3i";
  const auto b_path = root / "b.objc3i";
  auto a = EmitModule(root / "a.m", a_path, "test.duplicate_a", "int collide(void);");
  auto b = EmitModule(root / "b.m", b_path, "test.duplicate_b", "long collide(void);");
  assert(a.success && b.success && a.interface_artifact && b.interface_artifact);
  auto consumer = ModuleRequest(root / "use.m", "", "int use(void) { return collide(); }");
  consumer.emit_semantic_interface = false;
  consumer.interface_output_path.clear();
  consumer.imported_interfaces = {
      ImportOf(a_path, a.interface_artifact->identity),
      ImportOf(b_path, b.interface_artifact->identity)};
  auto result = Compile(consumer);
  assert(!result.success);
  bool duplicate_diagnostic = false;
  for (const auto &d : result.interface_import_diagnostics)
    duplicate_diagnostic |= d.code == "O3IFC132";
  assert(duplicate_diagnostic);
  fs::remove_all(root);
}

void TestCompleteExportIdentitiesAndPrivateDirectLookup() {
  const auto root = fs::temp_directory_path() / "objc3-interface-import-identities-test";
  fs::remove_all(root);
  fs::create_directories(root);
  const auto path = root / "identities.objc3i";
  auto provider = EmitModule(root / "identities.m", path, "test.identities",
      "struct ExportedRecord { int code; };\n"
      "enum ExportedStatus { StatusGood = 7, StatusBad = -3 };\n"
      "int record_code(struct ExportedRecord value);\n");
  assert(provider.success && provider.interface_artifact);
  const std::vector<llvm::StringRef> semantics = {
      "objc3.native-carrier-types.v1", "objc3.canonical-function-effects.v1"};
  auto sidecar = DecodeSemanticInterfaceSidecar(
      provider.interface_artifact->sidecar_json,
      provider.interface_artifact->source_bytes, semantics);
  assert(sidecar);

  auto private_direct = ImportOf(path, provider.interface_artifact->identity, false);
  auto transitive = ImportOf(path, provider.interface_artifact->identity, true);
  transitive.direct_import = false;
  transitive.reexported = true;
  auto consumer = ModuleRequest(root / "consumer.m", "",
      "int use_exports(void) { struct ExportedRecord value = { StatusGood }; "
      "return record_code(value) + StatusBad; }\n");
  consumer.emit_semantic_interface = false;
  // A repeated transitive input must not erase a later direct private import,
  // or leak its public/reexport flags into that direct dependency record.
  for (bool direct_first : {false, true}) {
    consumer.imported_interfaces = direct_first
        ? std::vector<InterfaceImportInput>{private_direct, transitive}
        : std::vector<InterfaceImportInput>{transitive, private_direct};
    auto result = Compile(consumer);
    assert(result.success);
    assert(result.visible_module_names == std::vector<std::string>{"test.identities"});
    assert(result.resolved_interface_dependencies.size() == 1);
    assert(!result.resolved_interface_dependencies.front().public_import);
    assert(!result.resolved_interface_dependencies.front().reexported);
    assert(result.imported_declarations.size() == sidecar->declarations.size());
    for (const auto &expected : sidecar->declarations) {
      auto actual = std::find_if(result.imported_declarations.begin(),
          result.imported_declarations.end(), [&](const auto &decl) {
            return decl.stable_id == expected.stable_id;
          });
      assert(actual != result.imported_declarations.end());
      assert(SameInterfaceDeclarationIdentity(expected, *actual));
    }
  }
  consumer.source_text = "int field_is_not_global(void) { return code; }\n";
  assert(!Compile(consumer).success);
  fs::remove_all(root);
}

void TestCxxBaseAndDefaultedImports() {
  const auto root = fs::temp_directory_path() / "objc3-cxx-structure-import";
  fs::remove_all(root); fs::create_directories(root);
  for (const char *standard : {"-std=c++20", "-std=c++23"}) {
    auto provider = ModuleRequest(root / "provider.cpp", "fixture.structure",
        "struct Empty {}; struct Base { int n; }; "
        "class Access : private Base, protected Empty { public: Access(int); int get() const; }; "
        "struct Derived : Base, Empty { Derived()=default; Derived(const Derived&)=default; ~Derived()=default; }; ");
    provider.language = BaseLanguage::Cxx; provider.objc3 = false; provider.objc_runtime.clear();
    provider.arguments = {standard};
    provider.interface_output_path = (root / "structure.objc3i").string();
    auto built = Compile(provider);
    assert(built.success && built.interface_artifact);
    auto consumer = provider;
    consumer.module_name.clear(); consumer.package_identity.clear();
    consumer.interface_output_path.clear(); consumer.emit_semantic_interface = false;
    consumer.input_path = (root / "consumer.cpp").string();
    consumer.source_text =
        "template<class T> concept public_base = requires(T *p) { static_cast<Base *>(p); }; "
        "static_assert(public_base<Derived>); static_assert(!public_base<Access>); "
        "static_assert(__is_standard_layout(Access)); "
        "int use() { Derived d{}; d.n=42; Derived copy(d); Access a(42); return copy.n+a.get(); }";
    consumer.imported_interfaces = {ImportOf(provider.interface_output_path, built.interface_artifact->identity)};
    auto imported = Compile(consumer);
    assert(imported.success && HasImported(imported, "Derived"));
  }
  fs::remove_all(root);
}

void TestLaterCxxOverloadConflicts() {
  const auto root = fs::temp_directory_path() / "objc3-cxx-overload-collision";
  fs::remove_all(root);
  fs::create_directories(root);
  auto cpp = [&](const char *file, const char *module, const char *source) {
    auto request = ModuleRequest(root / file, module, source);
    request.language = BaseLanguage::Cxx;
    request.objc3 = false;
    request.objc_runtime.clear();
    request.arguments = {"-std=c++20"};
    request.interface_output_path =
        (root / (std::string(module) + ".objc3i")).string();
    return request;
  };
  auto left = cpp("left.cpp", "left", "int clash(int); long clash(long);");
  auto right = cpp("right.cpp", "right", "double clash(long);");
  auto a = Compile(left), b = Compile(right);
  assert(a.success && b.success);
  auto consumer = cpp("client.cpp", "", "void use() {}");
  consumer.emit_semantic_interface = false;
  consumer.interface_output_path.clear();
  consumer.imported_interfaces = {
      ImportOf(left.interface_output_path, a.interface_artifact->identity),
      ImportOf(right.interface_output_path, b.interface_artifact->identity)};
  auto rejected = Compile(consumer);
  assert(!rejected.success);
  assert(std::any_of(rejected.interface_import_diagnostics.begin(),
                     rejected.interface_import_diagnostics.end(),
                     [](const auto &d) { return d.code == "O3IFC132"; }));
  fs::remove_all(root);
}

void TestRelativeArtifactsAndResponseFileLayoutFlags() {
  const auto caller_directory = fs::current_path();
  const auto root = fs::temp_directory_path() / "objc3-interface-import-working-directory";
  fs::remove_all(root);
  fs::create_directories(root);
  {
    std::ofstream response(root / "import flags.rsp");
    response << "-fshort-enums -std=c17\n";
    assert(response);
  }
  auto provider = ModuleRequest("packet.m", "test.response_layout",
      "enum Tiny { TinyGood = 1, TinyBad = 2 };\n"
      "int packet_code(enum Tiny value);\n");
  provider.working_directory = root.string();
  provider.arguments = {"@import flags.rsp"};
  provider.interface_output_path = (root / "packet.objc3i").string();
  auto emitted = Compile(provider);
  assert(emitted.success && emitted.interface_artifact);
  assert(fs::current_path() == caller_directory);

  auto consumer = ModuleRequest("consumer.m", "",
      "int use_packet(void) { return packet_code(TinyGood); }\n");
  consumer.emit_semantic_interface = false;
  consumer.working_directory = root.string();
  consumer.arguments = {"@import flags.rsp"};
  auto input = ImportOf("packet.objc3i", emitted.interface_artifact->identity);
  input.sidecar_path = "packet.objc3i.json";
  consumer.imported_interfaces = {input};
  assert(Compile(consumer).success);
  assert(fs::current_path() == caller_directory);

  // The same relative search root and response file apply on resolver and
  // source-directed paths, including the canonical interface's enum layout.
  InterfaceModuleRequest locked;
  locked.canonical_name = emitted.interface_artifact->identity.canonical_name;
  locked.locked_identity = emitted.interface_artifact->identity;
  consumer.imported_interfaces.clear();
  consumer.interface_search_paths = {"."};
  consumer.module_imports = {locked};
  assert(Compile(consumer).success);
  assert(fs::current_path() == caller_directory);
  consumer.source_directed_imports = true;
  consumer.source_text = "@import test.response_layout;\n"
      "int use_packet(void) { return packet_code(TinyGood); }\n";
  assert(Compile(consumer).success);
  assert(fs::current_path() == caller_directory);

  // Without the expanded ABI flag, reconstruction must reject the changed
  // enum representation even though the selected module/package lock is unchanged.
  consumer.arguments = {"-std=c17"};
  assert(!Compile(consumer).success);
  assert(fs::current_path() == caller_directory);
  fs::remove_all(root);
}
void TestPinnedRuntimeTypesSurvivePreparedImport() {
  const auto root=fs::temp_directory_path()/"objc3-runtime-declaration-import";
  fs::remove_all(root);
  fs::create_directories(root/"include/objc3c/runtime");
  {
    std::ofstream header(root/"include/objc3c/runtime/objc3_runtime_services.h");
    header<<RuntimeInterfaceHeaderSource().str();
  }
  auto provider=ModuleRequest(root/"provider.m","test.runtime_types",
      "#include <objc3c/runtime/objc3_runtime_services.h>\n"
      "int runtime_actor(objc3_actor_t *actor);\n"
      "objc3_task_t *runtime_task(objc3_task_t *task);\n");
  provider.arguments.push_back("-I"+(root/"include").string());
  const auto interface_path=root/"runtime.objc3i";
  provider.interface_output_path=interface_path.string();
  auto emitted=Compile(provider);
  assert(emitted.success && emitted.interface_artifact && emitted.interface_artifact->success);
  fs::remove_all(root/"include");
  auto consumer=ModuleRequest(root/"consumer.m","",
      "int use_runtime(void) {return runtime_actor((objc3_actor_t *)0) +\n"
      "    (runtime_task((objc3_task_t *)0)!=(objc3_task_t *)0);}\n");
  consumer.emit_semantic_interface=false;
  consumer.imported_interfaces={ImportOf(interface_path,emitted.interface_artifact->identity)};
  auto imported=Compile(consumer);
  assert(imported.success && HasImported(imported,"runtime_actor") &&
         HasImported(imported,"runtime_task"));
  fs::remove_all(root);
}

void TestNativeAttributeTemplateImports() {
  const auto root=fs::temp_directory_path()/"objc3-native-attribute-import";
  fs::remove_all(root);fs::create_directories(root);
  std::ifstream input(fs::path(OBJC3_INTERFACE_TEST_PACKAGE_FIXTURES)/"provider/declaration_attributes.h");
  assert(input);const std::string source((std::istreambuf_iterator<char>(input)),{});
  for(const char *standard:{"-std=c++20","-std=c++23"}) {
    auto provider=ModuleRequest(root/"provider.mm","test.native_attributes",source);
    provider.language=BaseLanguage::ObjectiveCxx;provider.arc=true;
    provider.arguments={standard};provider.module_owned_names=true;
    provider.interface_exports={"NativeDeclarationAttributes"};
    const auto interface_path=root/"test.native_attributes.objc3i";
    provider.interface_output_path=interface_path.string();
    auto emitted=Compile(provider);assert(emitted.success && emitted.interface_artifact);
    for(bool directed:{false,true}) {
      auto consumer=ModuleRequest(root/"consumer.mm","",
          std::string(directed ? "@import test.native_attributes;\n" : "")+
          "static_assert(sizeof(NativeDeclarationAttributes::Packet)==5);"
          "static_assert(alignof(NativeDeclarationAttributes::Slot<int,32>)==32);"
          "int use(){NativeDeclarationAttributes::ForeignBox<int> value{42};"
          "NativeDeclarationAttributes::EnabledMember conditional{40};"
          "return value.value+NativeDeclarationAttributes::Family<int>{40}.call(2)+"
          "NativeDeclarationAttributes::enabled(40)+NativeDeclarationAttributes::enabled(-40)+"
          "NativeDeclarationAttributes::enabled_template(40)+conditional.choose(-2);}");
      consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;
      consumer.arguments={standard};consumer.emit_semantic_interface=false;
      consumer.source_directed_imports=directed;
      if(directed) {
        InterfaceModuleRequest locked;locked.canonical_name="test.native_attributes";
        locked.locked_identity=emitted.interface_artifact->identity;
        consumer.interface_search_paths={root.string()};consumer.module_imports={locked};
      } else consumer.imported_interfaces={ImportOf(interface_path,emitted.interface_artifact->identity)};
      auto result=Compile(consumer);
      if(!result.success)std::fprintf(stderr,"%s\n",result.failure.c_str());
      for(const auto &diagnostic:result.diagnostics)std::fprintf(stderr,"%s\n",diagnostic.message.c_str());
      assert(result.success);
      auto invalid=consumer;
      invalid.source_text=std::string(directed?"@import test.native_attributes;\n":"")+
          "void invalid(){NativeDeclarationAttributes::checked(-1);"
          "NativeDeclarationAttributes::checked_template(-1);"
          "NativeDeclarationAttributes::inline_enabled(-1);NativeDeclarationAttributes::nonnegative_template(-1);"
          "auto pointer=&NativeDeclarationAttributes::provider_object_size;}";
      auto rejected=Compile(invalid);assert(!rejected.success);
      for(const char *message:{"negative value","negative template value","pass_object_size"})
        assert(std::any_of(rejected.diagnostics.begin(),rejected.diagnostics.end(),[&](const auto &d){return d.message.find(message)!=std::string::npos;}));
    }
  }
  fs::remove_all(root);
}

void TestUnnamedTemplateProjectionImports() {
  const auto root=fs::temp_directory_path()/"objc3-unnamed-template-import";
  fs::remove_all(root);fs::create_directories(root);
  std::ifstream input(fs::path(OBJC3_INTERFACE_TEST_PACKAGE_FIXTURES)/"provider/unnamed_template_projections.h");
  assert(input);const std::string source((std::istreambuf_iterator<char>(input)),{});
  for (const char *standard:{"-std=c++20","-std=c++23"}) {
    auto provider=ModuleRequest(root/"provider.mm","test.unnamed_projections",source);
    provider.language=BaseLanguage::ObjectiveCxx;provider.arc=true;provider.arguments={standard};
    provider.module_owned_names=true;provider.interface_exports={"NativeUnnamedTemplateProjections"};
    auto path=root/"test.unnamed_projections.objc3i";provider.interface_output_path=path.string();
    auto emitted=Compile(provider);
    if(!emitted.success)std::fprintf(stderr,"UNNAMED PROVIDER %s\n",emitted.failure.c_str());
    assert(emitted.success && emitted.interface_artifact);
    for(bool directed:{false,true}) {
      auto consumer=ModuleRequest(root/"consumer.mm","",std::string(directed?"@import test.unnamed_projections;\n":"")+R"(
        namespace P=NativeUnnamedTemplateProjections;
        static_assert(!__is_same(P::First,P::Second));
        static_assert(!__is_same(P::Ordered,P::Reversed));
        int use(){P::First a{17};P::Second b{25};P::Wrapped box{{42}};
          return P::provider_read(a,b)+P::provider_wrapped(box).value.value;}
      )");
      consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;consumer.arguments={standard};
      consumer.emit_semantic_interface=false;consumer.source_directed_imports=directed;
      if(directed) {
        InterfaceModuleRequest locked;locked.canonical_name="test.unnamed_projections";locked.locked_identity=emitted.interface_artifact->identity;
        consumer.interface_search_paths={root.string()};consumer.module_imports={locked};
      } else consumer.imported_interfaces={ImportOf(path,emitted.interface_artifact->identity)};
      auto result=Compile(consumer);
      if(!result.success)std::fprintf(stderr,"UNNAMED IMPORT %s\n",result.failure.c_str());
      for(const auto &d:result.diagnostics)std::fprintf(stderr,"%s\n",d.message.c_str());
      assert(result.success);
    }
    auto bridge=ModuleRequest(root/"bridge.mm","test.unnamed_bridge",R"(
      namespace Bridge {
        using First=NativeUnnamedTemplateProjections::First;
        using Wrapped=NativeUnnamedTemplateProjections::Wrapped;
        using Kind=NativeUnnamedTemplateProjections::Kind;
        inline Kind pass_kind(Kind value){return value;}
        inline First pass(First value){return value;}
        inline Wrapped pass_box(Wrapped value){return value;}
      }
    )");
    bridge.language=BaseLanguage::ObjectiveCxx;bridge.arc=true;bridge.arguments={standard};bridge.module_owned_names=true;
    bridge.interface_exports={"Bridge"};bridge.imported_interfaces={ImportOf(path,emitted.interface_artifact->identity)};
    auto bridge_path=root/"test.unnamed_bridge.objc3i";bridge.interface_output_path=bridge_path.string();
    auto projected=Compile(bridge);
    test::ReportFailure(projected);
    if(!projected.success)std::fprintf(stderr,"UNNAMED BRIDGE %s\n",projected.failure.c_str());
    assert(projected.success && projected.interface_artifact);
    auto consumer=ModuleRequest(root/"second-consumer.mm","",R"(
      int use(){Bridge::First value{42};Bridge::Wrapped box{{42}};
        return Bridge::pass(value).value+Bridge::pass_box(box).value.value+static_cast<int>(Bridge::pass_kind(Bridge::Kind::answer));}
    )");
    consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;consumer.arguments={standard};consumer.emit_semantic_interface=false;
    consumer.imported_interfaces={ImportOf(path,emitted.interface_artifact->identity),ImportOf(bridge_path,projected.interface_artifact->identity)};
    auto result=Compile(consumer);
    if(!result.success) {
      std::fprintf(stderr,"UNNAMED SECOND IMPORT %s\n",result.failure.c_str());
      for(const auto &diagnostic:result.diagnostics)std::fprintf(stderr,"%s\n",diagnostic.message.c_str());
    }
    assert(result.success);
  }
  fs::remove_all(root);
}

void TestStandardCoroutineTypesAndTraitsImports() {
  const auto root=fs::temp_directory_path()/"objc3-standard-coroutine-import";
  fs::remove_all(root);fs::create_directories(root);
  std::ifstream input(fs::path(OBJC3_INTERFACE_TEST_PACKAGE_FIXTURES)/"provider/standard_coroutines.h");
  assert(input);const std::string source((std::istreambuf_iterator<char>(input)),{});
  for(const char *standard:{"-std=c++20","-std=c++23"}) {
    auto provider=ModuleRequest(root/"provider.mm","test.standard_coroutines",source);
    provider.language=BaseLanguage::ObjectiveCxx;provider.arc=true;
    provider.arguments={standard};provider.module_owned_names=true;
    provider.interface_exports={"NativeStandardCoroutines"};
    const auto interface_path=root/"test.standard_coroutines.objc3i";
    provider.interface_output_path=interface_path.string();
    auto emitted=Compile(provider);assert(emitted.success && emitted.interface_artifact);
    auto other=provider;other.module_name="test.other_coroutines";
    other.interface_output_path=(root/"test.other_coroutines.objc3i").string();
    for(std::size_t at=0;(at=other.source_text->find("NativeStandardCoroutines",at))!=std::string::npos;at+=23)
      other.source_text->replace(at,24,"OtherStandardCoroutines");
    other.interface_exports={"OtherStandardCoroutines"};
    auto second=Compile(other);assert(second.success && second.interface_artifact);
    for(unsigned mode=0;mode!=4;++mode) {
      bool directed=mode & 1,late_header=mode & 2;
      auto consumer=ModuleRequest(root/"consumer.mm","",
          std::string(late_header ? "" : "#include <coroutine>\n")+(directed ? "@import test.standard_coroutines;\n@import test.other_coroutines;\n" : "")+
          (late_header ? "#include <coroutine>\n" : "")+
          "int use(){auto factory=NativeStandardCoroutines::closure(40);auto task=factory(2);"
          "auto generic=NativeStandardCoroutines::generic(40L);auto partial=NativeStandardCoroutines::external_generic(40);"
          "auto full=NativeStandardCoroutines::external_full(40L);auto no_op=NativeStandardCoroutines::noop();"
          "auto other=OtherStandardCoroutines::external_generic(40);"
          "auto copied=NativeStandardCoroutines::policy_copy(40);"
          "auto annotated=NativeStandardCoroutines::policy_pipeline(copied.get());"
          "return task.run()+int(generic.run())+partial.run()+int(full.run())+int(no_op.done())+other.run()+annotated.get();}");
      consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;
      consumer.arguments={standard,"-Werror=dangling"};consumer.emit_semantic_interface=false;
      consumer.source_directed_imports=directed;
      if(directed) {
        InterfaceModuleRequest locked;locked.canonical_name="test.standard_coroutines";
        locked.locked_identity=emitted.interface_artifact->identity;
        InterfaceModuleRequest other_locked;other_locked.canonical_name="test.other_coroutines";
        other_locked.locked_identity=second.interface_artifact->identity;
        consumer.interface_search_paths={root.string()};consumer.module_imports={locked,other_locked};
      } else consumer.imported_interfaces={ImportOf(interface_path,emitted.interface_artifact->identity),
          ImportOf(root/"test.other_coroutines.objc3i",second.interface_artifact->identity)};
      auto result=Compile(consumer);
      if(!result.success)std::fprintf(stderr,"%s\n",result.failure.c_str());
      for(const auto &diagnostic:result.diagnostics)std::fprintf(stderr,"%s\n",diagnostic.message.c_str());
      assert(result.success);
      consumer.source_text = *consumer.source_text +
          "\nvoid wrong(){auto borrowed=NativeStandardCoroutines::policy_borrow(42);(void)borrowed;}";
      auto rejected = Compile(consumer);
      assert(!rejected.success);
      assert(std::any_of(rejected.diagnostics.begin(), rejected.diagnostics.end(), [](const auto &diagnostic) {
        return diagnostic.message.find("will be destroyed at the end of the full-expression") != std::string::npos;
      }));
    }
    auto only=provider;only.module_name="test.standard_types_only";
    only.interface_output_path=(root/"test.standard_types_only.objc3i").string();
    only.source_text="#include <coroutine>\nnamespace NativeStandardCoroutines {using Handle=std::coroutine_handle<>; std::suspend_always suspend(Handle);}";
    auto typed=Compile(only);assert(typed.success && typed.interface_artifact);
    assert(typed.interface_artifact->sidecar_json.find("objc3.cxx-standard-coroutines.v1")!=std::string::npos);
    assert(typed.interface_artifact->sidecar_json.find("objc3.cxx-coroutine-bodies.v1")==std::string::npos);
    for(unsigned mode=0;mode!=4;++mode) {
      const bool directed=mode&1,late_header=mode&2;
      auto consumer=ModuleRequest(root/"types-only-consumer.mm","",
          std::string(late_header?"":"#include <coroutine>\n")+
          (directed?"@import test.standard_types_only;\n":"")+
          (late_header?"#include <coroutine>\n":"")+
          "void *use(NativeStandardCoroutines::Handle handle){return handle.address();}");
      consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;consumer.arguments={standard};
      consumer.emit_semantic_interface=false;consumer.source_directed_imports=directed;
      if(directed) {
        InterfaceModuleRequest locked;locked.canonical_name="test.standard_types_only";locked.locked_identity=typed.interface_artifact->identity;
        consumer.interface_search_paths={root.string()};consumer.module_imports={locked};
      } else consumer.imported_interfaces={ImportOf(root/"test.standard_types_only.objc3i",typed.interface_artifact->identity)};
      auto result=Compile(consumer);if(!result.success)std::fprintf(stderr,"%s\n",result.failure.c_str());
      for(const auto &diagnostic:result.diagnostics)std::fprintf(stderr,"%s\n",diagnostic.message.c_str());
      assert(result.success);
    }
    auto single=provider;single.module_name="test.single_coroutine_trait";
    const auto single_path=root/"test.single_coroutine_trait.objc3i";
    single.interface_output_path=single_path.string();
    single.source_text="#include <coroutine>\nnamespace NativeStandardCoroutines {struct Token {};struct Promise {}; }"
        "namespace std {template<>struct coroutine_traits<NativeStandardCoroutines::Token>{using promise_type=NativeStandardCoroutines::Promise;};}";
    auto trait=Compile(single);assert(trait.success && trait.interface_artifact);
    auto scope_check=ModuleRequest(root/"traits-lookup.mm","",
        "@import test.single_coroutine_trait;\n"
        "using Promise=std::coroutine_traits<NativeStandardCoroutines::Token>::promise_type;"
        "static_assert(__is_same(Promise,NativeStandardCoroutines::Promise));");
    scope_check.language=BaseLanguage::ObjectiveCxx;scope_check.arc=true;scope_check.arguments={standard};
    scope_check.emit_semantic_interface=false;scope_check.source_directed_imports=true;
    scope_check.interface_search_paths={root.string()};
    InterfaceModuleRequest single_locked;single_locked.canonical_name="test.single_coroutine_trait";single_locked.locked_identity=trait.interface_artifact->identity;
    scope_check.module_imports={single_locked};
    auto scoped=Compile(scope_check);assert(scoped.success);
    scope_check.source_text=*scope_check.source_text+"using Leaked=coroutine_traits;";
    auto leaked=Compile(scope_check);assert(!leaked.success);
    assert(std::any_of(leaked.diagnostics.begin(),leaked.diagnostics.end(),[](const auto &d){return d.message.find("coroutine_traits")!=std::string::npos;}));
  }
  fs::remove_all(root);
}

void TestCustomCoroutinePromiseRedeclarations() {
  const auto root=fs::temp_directory_path()/"objc3-custom-coroutine-import";
  fs::remove_all(root);fs::create_directories(root);
  std::ifstream input(fs::path(OBJC3_INTERFACE_TEST_PACKAGE_FIXTURES)/"provider/custom_coroutines.h");
  assert(input);const std::string source((std::istreambuf_iterator<char>(input)),{});
  for(const char *standard:{"-std=c++20","-std=c++23"}) {
    auto provider=ModuleRequest(root/"provider.mm","test.custom_coroutines",source);
    provider.language=BaseLanguage::ObjectiveCxx;provider.arc=true;
    provider.arguments={standard};provider.module_owned_names=true;
    provider.interface_exports={"NativeCustomCoroutines"};
    const auto interface_path=root/"test.custom_coroutines.objc3i";
    provider.interface_output_path=interface_path.string();
    auto emitted=Compile(provider);assert(emitted.success && emitted.interface_artifact);
    for(unsigned mode=0;mode!=4;++mode) {
      bool directed=mode & 1,late_header=mode & 2;
      auto consumer=ModuleRequest(root/"consumer.mm","",
          std::string(late_header ? "" : "#include <coroutine>\n")+(directed ? "@import test.custom_coroutines;\n" : "")+
          (late_header ? "#include <coroutine>\n" : "")+
          "int use(){auto factory=NativeCustomCoroutines::closure(40);auto task=factory(2);"
          "auto generic=NativeCustomCoroutines::generic(40L);return task.run()+int(generic.run());}");
      consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;
      consumer.arguments={standard};consumer.emit_semantic_interface=false;
      consumer.source_directed_imports=directed;
      if(directed) {
        InterfaceModuleRequest locked;locked.canonical_name="test.custom_coroutines";
        locked.locked_identity=emitted.interface_artifact->identity;
        consumer.interface_search_paths={root.string()};consumer.module_imports={locked};
      } else consumer.imported_interfaces={ImportOf(interface_path,emitted.interface_artifact->identity)};
      auto result=Compile(consumer);
      if(!result.success)std::fprintf(stderr,"%s\n",result.failure.c_str());
      for(const auto &diagnostic:result.diagnostics)std::fprintf(stderr,"%s\n",diagnostic.message.c_str());
      assert(result.success);
    }
  }
  fs::remove_all(root);
}

void TestCompilerVarargsMembersAreReused() {
  const auto root=fs::temp_directory_path()/"objc3-builtin-varargs-import";
  fs::remove_all(root);fs::create_directories(root);
  for(const char *standard:{"-std=c++20","-std=c++23"}) {
    auto provider=ModuleRequest(root/"provider.mm","test.varargs",
        "template<class T> inline T sum(int count,...) {"
        "__builtin_va_list args;__builtin_va_start(args,count);T value{};"
        "for(int i=0;i<count;++i)value+=__builtin_va_arg(args,T);"
        "__builtin_va_end(args);return value;}\n");
    provider.language=BaseLanguage::ObjectiveCxx;provider.arc=true;
    provider.arguments={standard};provider.module_owned_names=true;
    const auto interface_path=root/"test.varargs.objc3i";
    provider.interface_output_path=interface_path.string();
    auto emitted=Compile(provider);assert(emitted.success && emitted.interface_artifact);
    auto consumer=ModuleRequest(root/"consumer.mm","",
        "#include <memory>\n@import test.varargs;\n"
        "int use(){return sum<int>(2,20,22);}");
    consumer.language=BaseLanguage::ObjectiveCxx;consumer.arc=true;
    consumer.arguments={standard};consumer.emit_semantic_interface=false;
    consumer.source_directed_imports=true;
    InterfaceModuleRequest locked;
    locked.canonical_name="test.varargs";
    locked.locked_identity=emitted.interface_artifact->identity;
    consumer.interface_search_paths={root.string()};
    consumer.module_imports={locked};
    auto result=Compile(consumer);
    for(const auto &diagnostic:result.diagnostics)
      std::fprintf(stderr,"%s\n",diagnostic.message.c_str());
    if(!result.success)std::fprintf(stderr,"%s\n",result.failure.c_str());
    assert(result.success);
  }
  fs::remove_all(root);
}

} // namespace

int main() {
  test::IsolatedCases cases;
  cases.Run("TestProviderReplayOmitsClientPCH", TestProviderReplayOmitsClientPCH);
  cases.Run("TestAdmissionDiagnosticsUseInvocationFileSystem", TestAdmissionDiagnosticsUseInvocationFileSystem);
  cases.Run("TestAArch64ReplayUsesEffectiveDriverTarget", TestAArch64ReplayUsesEffectiveDriverTarget);
  cases.Run("TestPreparedImportBudgets", TestPreparedImportBudgets);
  cases.Run("TestPrimitiveABIProfilesRejectMismatchedConsumers", TestPrimitiveABIProfilesRejectMismatchedConsumers);
  cases.Run("TestLinkedWCharInterfaceABI", TestLinkedWCharInterfaceABI);
  cases.Run("TestThreeModuleSemanticLookupAndIdentity", TestThreeModuleSemanticLookupAndIdentity);
  cases.Run("TestPinnedRuntimeTypesSurvivePreparedImport", TestPinnedRuntimeTypesSurvivePreparedImport);
  cases.Run("TestCompilerVarargsMembersAreReused", TestCompilerVarargsMembersAreReused);
  cases.Run("TestStandardCoroutineTypesAndTraitsImports", TestStandardCoroutineTypesAndTraitsImports);
  cases.Run("TestCustomCoroutinePromiseRedeclarations", TestCustomCoroutinePromiseRedeclarations);
  cases.Run("TestNativeAttributeTemplateImports", TestNativeAttributeTemplateImports);
  cases.Run("TestUnnamedTemplateProjectionImports", TestUnnamedTemplateProjectionImports);
  cases.Run("TestBadLockAndMissingTransitiveArtifactFailBeforeImport", TestBadLockAndMissingTransitiveArtifactFailBeforeImport);
  cases.Run("TestCarrierPayloadNullabilityRejectsStaleLocks", TestCarrierPayloadNullabilityRejectsStaleLocks);
  cases.Run("TestSourceFreeObjectiveCContractLocks", TestSourceFreeObjectiveCContractLocks);
  cases.Run("TestImportedObjectiveCContractDiagnostics", TestImportedObjectiveCContractDiagnostics);
  cases.Run("TestInterfaceThreadStorageExecution", TestInterfaceThreadStorageExecution);
  cases.Run("TestInterfaceThreadStorageReexportLocks", TestInterfaceThreadStorageReexportLocks);
  cases.Run("TestLinkedObjectiveCIvarWidths", TestLinkedObjectiveCIvarWidths);
  cases.Run("TestDuplicateLookupNamesAreRejected", TestDuplicateLookupNamesAreRejected);
  cases.Run("TestCompleteExportIdentitiesAndPrivateDirectLookup", TestCompleteExportIdentitiesAndPrivateDirectLookup);
  cases.Run("TestRelativeArtifactsAndResponseFileLayoutFlags", TestRelativeArtifactsAndResponseFileLayoutFlags);
  cases.Run("TestLaterCxxOverloadConflicts", TestLaterCxxOverloadConflicts);
  cases.Run("TestCxxBaseAndDefaultedImports", TestCxxBaseAndDefaultedImports);
  return cases.Finish();
}
