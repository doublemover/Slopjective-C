#include "clang_foundation/interface_import.h"
#include "clang_foundation/interface_module_resolver.h"

#include <algorithm>
#include <cstdint>
#include <fstream>
#include <map>
#include <memory>
#include <set>
#include <tuple>
#include <utility>

#include "clang_foundation/interface_codec.h"
#include "clang_foundation/interface_emitter.h"
#include "clang_foundation/interface_include_guard.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Lex/MacroInfo.h"
#include "clang_foundation/interface_validation.h"
#include "clang_foundation/runtime_interface_types.h"
#include "standard_library_headers.h"
#include "clang/AST/ASTContext.h"
#include "clang/AST/Attr.h"
#include "clang/AST/ASTImporter.h"
#include "clang/AST/ASTImporterSharedState.h"
#include "clang/AST/Decl.h"
#include "clang/AST/DeclCXX.h"
#include "clang/AST/DeclTemplate.h"
#include "clang/AST/DeclContextInternals.h"
#include "clang/AST/RecursiveASTVisitor.h"
#include "clang/Basic/Diagnostic.h"
#include "clang/Basic/CodeGenOptions.h"
#include "clang/Basic/FileManager.h"
#include "clang/Basic/LangOptions.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Basic/TargetInfo.h"
#include "clang/Frontend/ASTUnit.h"
#include "clang/Frontend/TextDiagnosticBuffer.h"
#include "clang/Options/Options.h"
#include "llvm/Option/ArgList.h"
#include "clang/Tooling/Tooling.h"
#include "clang/UnifiedSymbolResolution/USRGeneration.h"
#include "llvm/ADT/ArrayRef.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/ADT/StringRef.h"
#include "llvm/ADT/Twine.h"
#include "llvm/Support/Error.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/VirtualFileSystem.h"

namespace objc3::clang_foundation {
namespace {
constexpr std::uint64_t kMaxInterfaceBytes = kInterfaceArtifactByteLimit;
const auto kSupportedSemantics = SupportedSemanticInterfaceCapabilities();

void Add(std::vector<InterfaceContractDiagnostic> &out, const llvm::Twine &code,
         const llvm::Twine &message, const llvm::Twine &subject = llvm::Twine()) {
  out.push_back({code.str(), message.str(), subject.str()});
}

bool SameIdentity(const InterfaceModuleIdentity &a,
                  const InterfaceModuleIdentity &b) {
  return std::tie(a.canonical_name, a.semantic_fingerprint, a.target_triple,
                  a.runtime_abi, a.extension_abi, a.language_revision,
                  a.language_profile, a.package_identity) ==
         std::tie(b.canonical_name, b.semantic_fingerprint, b.target_triple,
                  b.runtime_abi, b.extension_abi, b.language_revision,
                  b.language_profile, b.package_identity);
}

bool CompatibleTarget(const InterfaceModuleIdentity &module,
                      const InterfaceImportTarget &target) {
  return module.target_triple == target.target_triple &&
         module.runtime_abi == target.runtime_abi &&
         module.extension_abi == target.extension_abi &&
         module.language_revision == target.language_revision &&
         module.language_profile == target.language_profile;
}

bool ReadBoundedFile(llvm::StringRef path, std::string &contents,
                     std::vector<InterfaceContractDiagnostic> &diagnostics,
                     llvm::StringRef kind, InterfaceResourceUsage &usage,
                     const InterfaceResourceLimits &limits) {
  std::uint64_t size = 0;
  if (auto error = llvm::sys::fs::file_size(path, size)) {
    Add(diagnostics, "O3IFC130",
        llvm::Twine("cannot stat ") + kind + " artifact: " + error.message(), path);
    return false;
  }
  if (size > kMaxInterfaceBytes) {
    Add(diagnostics, "O3IFC130",
        llvm::Twine(kind) + " artifact exceeds the 32 MiB import bound", path);
    return false;
  }
  if (!ChargeInterfaceResource(usage.read_bytes, size, limits.read_bytes) ||
      !ChargeInterfaceResource(usage.selected_bytes, size, limits.selected_bytes)) {
    Add(diagnostics, kInterfaceResourceDiagnostic, "direct interface inputs exceed their aggregate byte budget");
    return false;
  }
  // Allocate only the already admitted byte count. A concurrent replacement or
  // growth must not make MemoryBuffer allocate/map an unbounded new file.
  std::ifstream input(path.str(), std::ios::binary);
  if (!input) {
    Add(diagnostics, "O3IFC130", llvm::Twine("cannot open ") + kind + " artifact", path);
    return false;
  }
  contents.resize(size);
  input.read(contents.data(), static_cast<std::streamsize>(size));
  const auto actual = static_cast<std::uint64_t>(input.gcount());
  if (input.bad() || (actual == size && input.peek() != std::char_traits<char>::eof())) {
    Add(diagnostics, "O3IFC130", llvm::Twine(kind) + " artifact changed or failed during bounded reading", path);
    return false;
  }
  if (actual < size) {
    usage.read_bytes -= size - actual;
    if (true) usage.selected_bytes -= size - actual;
    contents.resize(actual);
  }
  return true;
}

class ExportedDeclarationCollector final
    : public clang::RecursiveASTVisitor<ExportedDeclarationCollector> {
public:
  ExportedDeclarationCollector(clang::ASTContext &context,
                                const std::set<std::string> &expected_ids,
                                bool main_file_only=true)
      : context_(context), expected_ids_(expected_ids), main_file_only_(main_file_only) {}

  bool VisitNamedDecl(clang::NamedDecl *decl) {
    if (decl->isImplicit() || !decl->getLocation().isValid() ||
        (main_file_only_ && !context_.getSourceManager().isWrittenInMainFile(decl->getLocation())))
      return true;
    if (const auto *function = llvm::dyn_cast<clang::FunctionDecl>(decl);
        function && function->getDescribedFunctionTemplate()) return true;
    if (const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(decl);
        record && record->getDescribedClassTemplate()) return true;
    if (const auto *alias = llvm::dyn_cast<clang::TypeAliasDecl>(decl);
        alias && alias->getDescribedAliasTemplate()) return true;
    if (const auto *variable=llvm::dyn_cast<clang::VarDecl>(decl);
        variable && variable->getDescribedVarTemplate()) return true;
    const auto stable_id = ReadInterfaceDeclarationStableId(decl);
    if (stable_id.empty()) return true;
    if (expected_ids_.count(stable_id)) Declarations[stable_id] = decl;
    return true;
  }

  std::map<std::string, clang::NamedDecl *> Declarations;
private:
  clang::ASTContext &context_;
  const std::set<std::string> &expected_ids_;
  bool main_file_only_;
};

bool IsTranslationUnitLookupDeclaration(const clang::NamedDecl *decl) {
  if (const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(decl);
      record && record->getDescribedClassTemplate()) return false;
  if (const auto *variable=llvm::dyn_cast<clang::VarDecl>(decl);
      variable && (variable->getDescribedVarTemplate() || llvm::isa<clang::VarTemplateSpecializationDecl>(variable))) return false;
  if (const auto *alias = llvm::dyn_cast<clang::TypeAliasDecl>(decl);
      alias && alias->getDescribedAliasTemplate()) return false;
  if (const auto *function = llvm::dyn_cast<clang::FunctionDecl>(decl);
      function && (function->getDescribedFunctionTemplate() || function->getPrimaryTemplate())) return false;
  if (!decl->getIdentifier() && !llvm::isa<clang::UsingDirectiveDecl>(decl)) return false;
  const auto *context = decl->getDeclContext();
  while (context && context->isTransparentContext()) context = context->getParent();
  return context && context->isTranslationUnit();
}

class NamedDeclarationSnapshot final
    : public clang::RecursiveASTVisitor<NamedDeclarationSnapshot> {
public:
  bool VisitNamedDecl(clang::NamedDecl *decl) {
    Declarations.insert(decl);
    return true;
  }
  std::set<clang::NamedDecl *> Declarations;
};

// Native header templates may already have concrete definitions in the
// consumer. Only newly imported executable definitions need backend delivery.
class FunctionDefinitionSnapshot final
    : public clang::RecursiveASTVisitor<FunctionDefinitionSnapshot> {
public:
  bool shouldVisitImplicitCode() const { return true; }
  bool shouldVisitTemplateInstantiations() const { return true; }
  bool VisitFunctionDecl(clang::FunctionDecl *function) {
    if (function->doesThisDeclarationHaveABody())
      Definitions.insert(function->getCanonicalDecl());
    return true;
  }
  bool VisitVarDecl(clang::VarDecl *variable) {
    if (variable->isThisDeclarationADefinition()!=clang::VarDecl::DeclarationOnly)
      Variables.insert(variable->getCanonicalDecl());
    return true;
  }
  std::set<const clang::FunctionDecl *> Definitions;
  std::set<const clang::VarDecl *> Variables;
};

// The target compiler owns va_list and its implicit C++ special members.
// Reusing those declarations avoids duplicate default constructors when a
// consumer has already instantiated varargs helpers from <string>/<memory>.
void SeedCompilerBuiltinDeclarations(clang::ASTImporter &importer,
    clang::ASTContext &source,clang::ASTContext &target) {
  auto *from=llvm::dyn_cast_or_null<clang::RecordDecl>(source.getVaListTagDecl());
  auto *to=llvm::dyn_cast_or_null<clang::RecordDecl>(target.getVaListTagDecl());
  if(!from || !to)return;
  importer.MapImported(from,to);
  importer.MapImported(source.getBuiltinVaListDecl(),target.getBuiltinVaListDecl());
  std::map<std::pair<unsigned,std::string>,clang::NamedDecl *> members;
  for(auto *declaration:to->decls())
    if(auto *named=llvm::dyn_cast<clang::NamedDecl>(declaration)) {
      const auto usr=ReadInterfaceDeclarationStableId(named);
      if(!usr.empty())members.emplace(std::pair{unsigned(named->getKind()),usr},named);
    }
  for(auto *declaration:from->decls())
    if(auto *named=llvm::dyn_cast<clang::NamedDecl>(declaration)) {
      const auto found=members.find({unsigned(named->getKind()),ReadInterfaceDeclarationStableId(named)});
      if(found!=members.end())importer.MapImported(named,found->second);
    }
}

// A dependency is parsed again as an include of each importing interface.
// Reuse its admitted exports by exact sidecar identity, rather than asking
// structural lookup to reconstruct dependent alias expression equivalence.
// This mapping is session-local and only covers successfully imported locks.
void MapAdmittedDependencyDeclaration(clang::ASTImporter &importer,
    clang::NamedDecl *from,clang::NamedDecl *to) {
  importer.MapImported(from,to);
  auto *source=llvm::dyn_cast<clang::TemplateDecl>(from);
  auto *target=llvm::dyn_cast<clang::TemplateDecl>(to);
  if(!source || !target)return;
  if(source->getTemplatedDecl() && target->getTemplatedDecl())
    importer.MapImported(source->getTemplatedDecl(),target->getTemplatedDecl());
  auto parameters=[&](auto &&self,clang::TemplateParameterList *left,
                       clang::TemplateParameterList *right)->void {
    if(left->size()!=right->size())return;
    for(unsigned i=0;i<left->size();++i) {
      auto *a=left->getParam(i);auto *b=right->getParam(i);
      if(a->getKind()!=b->getKind())continue;
      importer.MapImported(a,b);
      if(auto *nested=llvm::dyn_cast<clang::TemplateTemplateParmDecl>(a))
        self(self,nested->getTemplateParameters(),
            llvm::cast<clang::TemplateTemplateParmDecl>(b)->getTemplateParameters());
    }
  };
  parameters(parameters,source->getTemplateParameters(),target->getTemplateParameters());
}

// The checked native headers have already been parsed in the consumer. Match
// their written declarations by immutable file bytes, spelling offset and
// native identity, then verify the AST's printed declaration too. Reuse those
// declarations instead of cloning a second standard library into the same TU.
// The AST check also prevents matching different macro-selected definitions
// merely because they came from the same physical header bytes.
class StandardHeaderDeclarations final {
  clang::ASTContext &context;
  std::map<clang::FileID,std::string> digests;
  llvm::SmallPtrSet<const clang::Decl *,32> visited;
public:
  using Key=std::tuple<unsigned,std::string,unsigned,std::string>;
  std::map<Key,clang::NamedDecl *> declarations;
  std::map<Key,std::vector<clang::NamedDecl *>> occurrences;
  explicit StandardHeaderDeclarations(clang::ASTContext &context):context(context) {}
  bool VisitNamedDecl(clang::NamedDecl *declaration) {
    // Parameters belong to their function import. Mapping them independently
    // can bind an instantiated prototype to a different explicit specialization.
    const bool storage=llvm::isa<clang::FieldDecl,clang::IndirectFieldDecl>(declaration);
    if((declaration->isImplicit() && !storage) || llvm::isa<clang::ParmVarDecl>(declaration) ||
        !IsStandardLibraryDeclaration(declaration,context))return true;
    const auto &source=context.getSourceManager();
    const auto [file,offset]=source.getDecomposedLoc(source.getSpellingLoc(declaration->getLocation()));
    auto [entry,inserted]=digests.try_emplace(file);
    if(inserted){bool invalid=false;auto bytes=source.getBufferData(file,&invalid);if(invalid)return true;entry->second=ComputeInterfaceSourceSha256(bytes);}
    if(entry->second.empty())return true;
    llvm::SmallString<128> usr;
    if(clang::index::generateUSRForDecl(declaration,usr)) {
      // Anonymous storage fields deliberately have no Clang USR. Their native
      // owner and field index provide an exact identity, including unnamed
      // bit-fields and the implicit field of an anonymous struct/union.
      auto *field=llvm::dyn_cast<clang::FieldDecl>(declaration);
      if(!field)return true;
      llvm::SmallString<128> owner;
      if(clang::index::generateUSRForDecl(field->getParent(),owner))return true;
      const auto index=clang::ASTImporter::getFieldIndex(field);
      if(!index)return true;
      usr.clear();llvm::raw_svector_ostream identity(usr);
      identity<<owner<<"@native-field-index@"<<*index;
    }
    const Key key{unsigned(declaration->getKind()),entry->second,offset,usr.str().str()};
    occurrences[key].push_back(declaration);
    auto [found,added]=declarations.emplace(key,declaration);
    if(!added && found->second && found->second->getCanonicalDecl()!=declaration->getCanonicalDecl() &&
        (found->second->getFriendObjectKind()==clang::Decl::FOK_None ||
         declaration->getFriendObjectKind()==clang::Decl::FOK_None))found->second=nullptr;
    return true;
  }
  void TraverseDecl(clang::Decl *declaration) {
    if(!declaration || (declaration->isImplicit() &&
        !llvm::isa<clang::FieldDecl,clang::IndirectFieldDecl>(declaration)) ||
        !visited.insert(declaration).second)return;
    if(auto *friend_declaration=llvm::dyn_cast<clang::FriendDecl>(declaration))
      TraverseDecl(friend_declaration->getFriendDecl());
    if(auto *instantiation=llvm::dyn_cast<clang::ExplicitInstantiationDecl>(declaration)) {
      const auto &source=context.getSourceManager();
      auto location=source.getSpellingLoc(instantiation->getLocation());
      if(location.isValid() && source.isInSystemHeader(location) &&
          HasStandardLibraryHeaderAncestor(source.getFileID(location),source))
        TraverseDecl(instantiation->getSpecialization());
    }
    if(auto *named=llvm::dyn_cast<clang::NamedDecl>(declaration))VisitNamedDecl(named);
    // Instantiating a class can introduce another friend redeclaration of a
    // native primary. It shares the written header location and canonical
    // entity, but its pointer is distinct from the pattern's declaration.
    for(auto *redecl:declaration->redecls())
      if(redecl!=declaration)TraverseDecl(redecl);
    if(auto *pattern=llvm::dyn_cast<clang::TemplateDecl>(declaration)) {
      TraverseDecl(pattern->getTemplatedDecl());
      for(auto *parameter:*pattern->getTemplateParameters())TraverseDecl(parameter);
      if(auto *record=llvm::dyn_cast<clang::ClassTemplateDecl>(pattern);
          record && IsStandardLibraryDeclaration(record,context))
        for(auto *specialization:record->specializations())
          for(auto *member:specialization->decls())
            if(llvm::isa<clang::FriendDecl>(member))TraverseDecl(member);
    }
    if(auto *context=llvm::dyn_cast<clang::DeclContext>(declaration))
      for(auto *child:context->decls())TraverseDecl(child);
    if(auto *function=llvm::dyn_cast<clang::FunctionDecl>(declaration))
      for(auto *parameter:function->parameters())TraverseDecl(parameter);
  }
};

void SeedStandardHeaderDeclarations(clang::ASTImporter &importer,
    clang::ASTContext &source,clang::ASTContext &target,
    const StandardHeaderDeclarations &target_declarations,
    std::vector<clang::NamedDecl *> &definitions) {
  StandardHeaderDeclarations from(source);from.TraverseDecl(source.getTranslationUnitDecl());
  auto printed=[](const clang::NamedDecl *declaration,const clang::ASTContext &context) {
    std::string result;llvm::raw_string_ostream out(result);
    clang::PrintingPolicy policy(context.getLangOpts());
    policy.PrintAsCanonical=true;
    policy.SuppressInlineNamespace=static_cast<unsigned>(clang::PrintingPolicy::SuppressInlineNamespaceMode::None);
    declaration->print(out,policy);return StandardHeaderTokenIdentity(result,context.getLangOpts());
  };
  std::vector<std::pair<clang::NamedDecl *,clang::NamedDecl *>> matched;
  {
  StandardHeaderWrittenExceptionSpecs source_exceptions(source),target_exceptions(target);
  for(const auto &[key,left]:from.declarations) {
    auto found=target_declarations.declarations.find(key);
    if(!left || found==target_declarations.declarations.end() || !found->second)continue;
    auto *right=found->second;
    const bool namespaced=llvm::isa<clang::NamespaceDecl>(left);
    const auto right_text=namespaced?std::string():printed(right,target);
    for(auto *occurrence:from.occurrences.at(key)) {
      if(!namespaced && printed(occurrence,source)!=right_text)continue;
      matched.emplace_back(occurrence,right);
    }
  }
  }
  // Each written declaration has its own verified match. Do not also map a
  // template's children here: instantiated friends can share a redeclaration
  // chain while their template and function representatives are different
  // written declarations. Recursively seeding children would overwrite an
  // already established mapping to another redeclaration of the same entity.
  for(auto [left,right]:matched) {
    importer.MapImported(left,right);
    // A checked native defaulted declaration can already exist in the consumer
    // without its lazily synthesized body. Reusing its AST identity must also
    // carry the source's actual odr-use into the consumer Sema/CodeGen phase.
    const auto *source=llvm::dyn_cast<clang::FunctionDecl>(left);
    auto *target=llvm::dyn_cast<clang::FunctionDecl>(right);
    if(source && target && source->isUsed() && target->isDefaulted() &&
        !target->isDeleted() && !target->isDependentContext() &&
        !target->doesThisDeclarationHaveABody())definitions.push_back(target);
  }
}

class DefinitionTrackingImporter final : public clang::ASTImporter {
public:
  using clang::ASTImporter::ASTImporter;
  const std::set<const clang::FunctionDecl *> *Existing = nullptr;
  const std::set<const clang::VarDecl *> *ExistingVariables = nullptr;
  std::vector<clang::NamedDecl *> Definitions;
  void Imported(clang::Decl *from, clang::Decl *to) override {
    const auto *named=llvm::dyn_cast<clang::NamedDecl>(from);
    // Key-path literals carry private descriptor/accessor definitions. They
    // are reconstructed in the interface AST and must reach CodeGen together
    // with imported inline bodies that reference them.
    const bool keypath_helper=named && named->isImplicit() &&
        named->getIdentifier() && named->getName().starts_with("__objc3_keypath_");
    auto *variable=llvm::dyn_cast<clang::VarDecl>(to);
    const auto *source_variable=llvm::dyn_cast<clang::VarDecl>(from);
    if (variable && source_variable && !source_variable->getDescribedVarTemplate() &&
        !llvm::isa<clang::VarTemplatePartialSpecializationDecl>(source_variable) &&
        variable->isThisDeclarationADefinition()!=clang::VarDecl::DeclarationOnly &&
        source_variable->isThisDeclarationADefinition()!=clang::VarDecl::DeclarationOnly &&
        variable->hasGlobalStorage() && (variable->isInline() ||
            (keypath_helper && source_variable->getStorageClass()==clang::SC_Static)) &&
        !variable->getDeclContext()->isDependentContext() &&
        !variable->getType()->isDependentType() &&
        !ExistingVariables->count(variable->getCanonicalDecl()))
      Definitions.push_back(variable);
    auto *function=llvm::dyn_cast<clang::FunctionDecl>(to);
    const auto *source=llvm::dyn_cast<clang::FunctionDecl>(from);
    if (function && source && !source->getDescribedFunctionTemplate() &&
        source->doesThisDeclarationHaveABody() &&
        function->doesThisDeclarationHaveABody() &&
        !function->isDependentContext() &&
        (function->isInlined() ||
         (keypath_helper && source->getStorageClass()==clang::SC_Static) ||
         function->getTemplateSpecializationKind()==clang::TSK_ImplicitInstantiation ||
         function->hasAttr<clang::ObjC3IsolationThunkAttr>()) &&
        !Existing->count(function->getCanonicalDecl()))
      Definitions.push_back(function);
  }
};

bool ImportNativeCxxLoweringHooks(DefinitionTrackingImporter &importer,
    clang::ASTContext &source,InterfaceImportReport &report,llvm::StringRef module) {
  // Sema instantiates these implicit lowering dependencies, then discards its
  // temporary call expression. They are not references in the published body;
  // importing that body alone cannot deliver them to the consumer backend.
  for(const char *name:{"__objc3_async_frame_capture","__objc3_async_frame_value_ops",
                       "__objc3_async_frame_result_type","__objc3_async_cf_result_ops",
                       "__objc3_async_from_frame"})
    for(auto *declaration:source.getTranslationUnitDecl()->lookup(&source.Idents.get(name))) {
      const auto *hook=llvm::dyn_cast<clang::FunctionTemplateDecl>(declaration);
      if(!hook || !IsQualifiedRuntimeLoweringHook(hook,source))continue;
      for(auto *specialization:hook->specializations()) {
        if(!specialization->doesThisDeclarationHaveABody())continue;
        if(!IsQualifiedRuntimeLoweringHook(specialization,source)) {
          Add(report.diagnostics,"O3IFC142","native C++ lowering hook specialization does not belong to the qualified SDK",module);
          return false;
        }
        auto imported=importer.Import(specialization);
        if(!imported) {
          Add(report.diagnostics,"O3IFC142",
              "could not import native C++ lowering hook: "+llvm::toString(imported.takeError()),module);
          return false;
        }
        auto *function=llvm::dyn_cast<clang::FunctionDecl>(*imported);
        if(!function || !function->hasBody() || !function->getPrimaryTemplate()) {
          Add(report.diagnostics,"O3IFC143","native C++ lowering hook lost its instantiated definition",module);
          return false;
        }
      }
    }
  return true;
}

bool CheckExportCollisions(
    const std::vector<InterfaceDeclarationIdentity> &declarations,
    bool allow_function_overloads,
    std::vector<InterfaceContractDiagnostic> &diagnostics) {
  std::map<std::string, std::vector<InterfaceDeclarationIdentity>> by_name;
  for (const auto &decl : declarations) {
    if (decl.kind == "ObjCMethod" || decl.kind == "ObjCProperty" ||
        decl.kind == "ObjCIvar" || decl.kind == "Field" ||
        (decl.kind == "ObjCCategory" || decl.kind == "UsingDirective"))
      continue;
    const bool is_tag = decl.kind == "Record" || decl.kind == "CXXRecord" ||
                        decl.kind == "Enum";
    const std::string lookup_key = HasCxxStandardLibrarySpecializationIdentity(decl)
          ? "standard-library-specialization:" + decl.stable_id
          : HasCxxCoroutineTraitsSpecializationIdentity(decl)
          ? "coroutine-traits-specialization:" + decl.stable_id
          : HasCxxVariableSpecializationIdentity(decl)
          ? "variable-specialization:" + decl.stable_id
          : (decl.kind == "ObjCProtocol" ? "protocol:"
                                    : is_tag                    ? "tag:"
                                                                : "ordinary:") +
                                   decl.qualified_name;
    auto &prior_declarations = by_name[lookup_key];
    bool repeated = false;
    for (const auto &prior : prior_declarations) {
      if (SameInterfaceDeclarationIdentity(prior, decl)) {
        repeated = true;
        continue; // The same canonical declaration can be re-exported.
      }
      if (CanShareInterfaceFunctionLookup(prior,decl,allow_function_overloads))
        continue;
      Add(diagnostics, "O3IFC132",
          "multiple imported modules provide incompatible declarations with "
          "the same lookup name",
          decl.qualified_name);
      return false;
    }
    if (!repeated)
      prior_declarations.push_back(decl);
  }
  return true;
}

std::string ModuleImportFailure(const InterfaceModuleIdentity &module,
                                const llvm::Twine &reason) {
  return (llvm::Twine("interface '") + module.canonical_name + "' " + reason).str();
}
} // namespace

struct InterfaceImportSession::Impl {
  struct Module {
    InterfaceImportInput input;
    SemanticInterfaceSidecar sidecar;
    std::string source_bytes;
    // Tooling's virtual-file MemoryBuffers borrow these strings. Keep them
    // alive until after the AST, including deferred source location imports.
    clang::tooling::FileContentMappings virtual_files;
    std::unique_ptr<clang::ASTUnit> ast;
    // Owned by ast's DiagnosticsEngine after parsing ends. ASTImporter can
    // diagnose the source AST long after TextDiagnosticPrinter::EndSourceFile.
    clang::TextDiagnosticBuffer *import_diagnostics = nullptr;
  };
  InterfaceImportTarget target;
  InterfaceResourceUsage resource_usage;
  std::vector<Module> modules;
  std::vector<std::size_t> import_order;
  std::vector<InterfaceDependency> direct_dependencies;
  std::set<std::string> visible_modules;
};

InterfaceImportSession::InterfaceImportSession(std::unique_ptr<Impl> impl)
    : impl_(std::move(impl)) {}
InterfaceImportSession::~InterfaceImportSession() = default;
InterfaceResourceUsage InterfaceImportSession::GetResourceUsage() const {
  return impl_->resource_usage;
}
InterfaceImportSession::InterfaceImportSession(InterfaceImportSession &&) noexcept = default;
InterfaceImportSession &InterfaceImportSession::operator=(InterfaceImportSession &&) noexcept = default;

std::vector<std::string> BuildInterfaceASTArguments(
    llvm::ArrayRef<std::string> user_arguments, llvm::StringRef language,
    llvm::StringRef standard, const InterfaceImportTarget &target) {
  std::vector<std::string> args = {"-fsyntax-only", "-x", language.str(),
                                   "-std=" + standard.str()};
  // Retain complete semantic options, using the driver's own operand arity.
  // Dependency/output options must not consume a later header-root option or
  // publish files while a provider interface is reparsed.
  // A consumer PCH belongs to its own translation unit. Loading it here
  // would apply the consumer's serialized state to every provider replay.
  llvm::SmallVector<const char *,32> input;
  for(const auto &argument:user_arguments)input.push_back(argument.c_str());
  unsigned missing_index=0,missing_count=0;
  auto parsed=clang::getDriverOptTable().ParseArgs(input,missing_index,missing_count,
      llvm::opt::Visibility(clang::options::ClangOption));
  bool skip_forwarded_pch_path = false;
  for(const auto *argument:parsed) {
    const auto &option=argument->getOption();
    using namespace clang::options;
    // Restricting visibility excludes joined clang-cl spellings such as /w,
    // which otherwise misinterpret an absolute POSIX executable path.
    // Preserve normal diagnostics for unknown GNU option spellings.
    if(option.matches(OPT_UNKNOWN) && !argument->getSpelling().starts_with("-"))continue;
    if (option.matches(OPT_Xclang)) {
      if (skip_forwarded_pch_path) {
        skip_forwarded_pch_path = false;
        continue;
      }
      if (llvm::StringRef(argument->getValue()) == "-include-pch") {
        skip_forwarded_pch_path = true;
        continue;
      }
    }
    if(option.matches(OPT_INPUT) || option.matches(OPT_Action_Group) ||
       option.matches(OPT_M_Group) || option.matches(OPT_o) ||
       option.matches(OPT_x) || option.matches(OPT_target) ||
       option.matches(OPT__serialize_diags) || option.matches(OPT_save_temps_EQ) ||
       option.matches(OPT_ftime_trace) || option.matches(OPT_ftime_trace_EQ) ||
       option.matches(OPT_dependency_file) || option.matches(OPT_include_pch))continue;
    llvm::opt::ArgStringList rendered;argument->render(parsed,rendered);
    for(const char *value:rendered)args.emplace_back(value);
  }
  if (!target.target_triple.empty())
    args.push_back("--target=" + target.target_triple);
  if(llvm::Triple(target.target_triple).isX86())
    args.push_back(target.native_asm_dialect == 1 ? "-masm=intel" : "-masm=att");
  if (target.objc && !target.objc_runtime.empty())
    args.push_back("-fobjc-runtime=" + target.objc_runtime);
  if (target.objc && target.arc) args.push_back("-fobjc-arc");
  if (target.blocks) args.push_back("-fblocks");
  if (target.objc3) {
    args.push_back("-fobjc-version=3");
    if (!target.objc3_profile.empty())
      args.push_back("-fobjc3-profile=" + target.objc3_profile);
    if (target.strict_concurrency)
      args.push_back("-fobjc3-strict-concurrency");
  }
  return args;
}
std::unique_ptr<InterfaceImportSession> InterfaceImportSession::Prepare(
    const std::vector<InterfaceImportInput> &inputs,
    const InterfaceImportTarget &target,
    std::vector<InterfaceContractDiagnostic> &diagnostics) {
  auto impl = std::make_unique<Impl>();
  impl->target = target;
  if (inputs.empty()) return std::unique_ptr<InterfaceImportSession>(
      new InterfaceImportSession(std::move(impl)));

  const auto &limits = target.resource_limits;
  auto &usage = impl->resource_usage;
  auto charge = [&](std::uint64_t &used, std::uint64_t amount, std::uint64_t limit,
                     llvm::StringRef name) {
    if (ChargeInterfaceResource(used, amount, limit)) return true;
    Add(diagnostics, kInterfaceResourceDiagnostic,
        llvm::Twine("interface import exceeds its ") + name + " budget");
    return false;
  };
  if (inputs.size() > limits.selected_modules) {
    Add(diagnostics, kInterfaceResourceDiagnostic, "direct interface requests exceed the module budget");
    return nullptr;
  }
  std::map<std::string, std::size_t> module_index;
  for (const auto &input : inputs) {
    if (input.source_path.empty() || input.locked_identity.canonical_name.empty()) {
      Add(diagnostics, "O3IFC131",
          "interface source path and locked canonical module identity are required",
          input.source_path);
      continue;
    }
    std::string sidecar_path = input.sidecar_path.empty()
        ? input.source_path + ".json" : input.sidecar_path;
    std::string source_bytes, sidecar_json;
    if (!ReadBoundedFile(input.source_path, source_bytes, diagnostics, "source", usage, limits) ||
        !ReadBoundedFile(sidecar_path, sidecar_json, diagnostics, "sidecar", usage, limits)) {
      if (!diagnostics.empty() && diagnostics.back().code == kInterfaceResourceDiagnostic)
        return nullptr;
      continue;
    }
    auto sidecar = DecodeSemanticInterfaceSidecar(
        sidecar_json, source_bytes,
        llvm::ArrayRef<llvm::StringRef>(kSupportedSemantics));
    if (!sidecar) {
      Add(diagnostics, "O3IFC133",
          llvm::Twine("invalid interface sidecar: ") + llvm::toString(sidecar.takeError()),
          input.locked_identity.canonical_name);
      continue;
    }
    if (!charge(usage.decoded_declarations, sidecar->declarations.size(),
                limits.decoded_declarations, "decoded declaration work")) return nullptr;
    if (!SameIdentity(sidecar->module, input.locked_identity)) {
      Add(diagnostics, "O3IFC134",
          "sidecar identity does not match the dependency lock",
          input.locked_identity.canonical_name);
      continue;
    }
    if (!CompatibleTarget(sidecar->module, target)) {
      Add(diagnostics, "O3IFC135",
          "interface target, runtime, extension ABI, language revision, or profile differs from the consumer",
          input.locked_identity.canonical_name);
      continue;
    }
    std::set<std::string> groups;
    for (const auto &group : input.spi_groups) {
      if (input.spi_groups.size() > 64 || !IsValidSPIGroup(group) ||
          !groups.insert(group).second ||
          std::none_of(sidecar->declarations.begin(),
                       sidecar->declarations.end(),
                       [&](const auto &d) { return d.spi_group == group; }))
        Add(diagnostics, "O3IFC159",
            "SPI grants require distinct existing groups on the exact provider",
            group);
    }
    if (!input.direct_import && !input.spi_groups.empty())
      Add(diagnostics, "O3IFC159", "SPI grants require a direct import",
          sidecar->module.canonical_name);
    const auto existing = module_index.find(sidecar->module.canonical_name);
    if (existing != module_index.end()) {
      auto &prior = impl->modules[existing->second];
      if (!SameIdentity(prior.sidecar.module, sidecar->module) ||
          prior.source_bytes != source_bytes)
        Add(diagnostics, "O3IFC136",
            "the same canonical module name was resolved to conflicting artifacts",
            sidecar->module.canonical_name);
      prior.input.spi_groups.insert(prior.input.spi_groups.end(),
                                    input.spi_groups.begin(),
                                    input.spi_groups.end());
      std::sort(prior.input.spi_groups.begin(), prior.input.spi_groups.end());
      prior.input.spi_groups.erase(std::unique(prior.input.spi_groups.begin(),
                                               prior.input.spi_groups.end()),
                                   prior.input.spi_groups.end());
      if (input.direct_import) {
        if (prior.input.direct_import) {
          prior.input.public_import |= input.public_import;
          prior.input.reexported |= input.reexported;
        } else {
          prior.input.direct_import = true;
          prior.input.public_import = input.public_import;
          prior.input.reexported = input.reexported;
        }
      }
      continue;
    }

    if (!charge(usage.selected_modules, 1, limits.selected_modules, "selected module") ||
        !charge(usage.selected_declarations, sidecar->declarations.size(), limits.selected_declarations, "selected declaration") ||
        !charge(usage.dependency_edges, sidecar->dependencies.size(), limits.dependency_edges, "dependency-edge"))
      return nullptr;
    Impl::Module module;
    module.input = input;
    module.sidecar = std::move(*sidecar);
    module.source_bytes = std::move(source_bytes);
    module_index.emplace(module.sidecar.module.canonical_name, impl->modules.size());
    impl->modules.push_back(std::move(module));
  }
  if (!diagnostics.empty()) return nullptr;

  std::vector<InterfaceDependencyNode> graph_nodes;
  graph_nodes.reserve(impl->modules.size());
  for (const auto &module : impl->modules)
    graph_nodes.push_back({module.sidecar.module, module.sidecar.dependencies});
  auto graph = ResolveInterfaceDependencyGraph(graph_nodes, limits);
  for (const auto &d : graph.diagnostics)
    Add(diagnostics, d.code, d.message,
        llvm::join(d.modules, ", "));
  if (!graph.ok()) return nullptr;

  // Parse in dependency-first order. A dependent canonical interface can
  // include prior emitted interfaces, so parsing every source standalone
  // before graph resolution is both order-dependent and semantically wrong.
  for (const auto &name : graph.topological_order) {
    const auto index = module_index.at(name);
    auto &module = impl->modules[index];
    if (!charge(usage.parser_input_bytes, module.source_bytes.size(), limits.parser_input_bytes, "parser input byte") ||
        !charge(usage.parser_declarations, module.sidecar.declarations.size(), limits.parser_declarations, "parser declaration work"))
      return nullptr;
    auto &virtual_files=module.virtual_files;
    llvm::SmallString<256> include_directory(module.input.source_path);
    llvm::sys::path::remove_filename(include_directory);
    std::vector<InterfaceSourceArtifact> dependency_sources;
    std::set<std::string> dependency_closure;
    std::vector<std::string> dependency_worklist;
    for (const auto &dependency : module.sidecar.dependencies)
      dependency_worklist.push_back(dependency.module.canonical_name);
    for (std::size_t cursor = 0; cursor < dependency_worklist.size(); ++cursor) {
      // Appending nested dependencies can reallocate this worklist.
      const auto dependency_name = dependency_worklist[cursor];
      if (!dependency_closure.insert(dependency_name).second) continue;
      const auto dep_it = module_index.find(dependency_name);
      if (dep_it == module_index.end() || !impl->modules[dep_it->second].ast) {
        Add(diagnostics, "O3IFC140",
            "dependency was not parsed before its importing module",
            dependency_name);
        continue;
      }
      const auto &provider = impl->modules[dep_it->second];
      for (const auto &nested : provider.sidecar.dependencies)
        dependency_worklist.push_back(nested.module.canonical_name);
      // A dependency has both a retained virtual-file mapping and a temporary
      // declaration/source proof during replay. Budget both before copying.
      if (!charge(usage.parser_input_bytes, provider.source_bytes.size(), limits.parser_input_bytes, "parser input byte") ||
          !charge(usage.parser_input_bytes, provider.source_bytes.size(), limits.parser_input_bytes, "parser input byte") ||
          !charge(usage.parser_declarations, provider.sidecar.declarations.size(), limits.parser_declarations, "parser declaration work"))
        return nullptr;
      llvm::SmallString<256> include_path(include_directory);
      llvm::sys::path::append(include_path, BuildInterfaceIncludePath(dependency_name));
      virtual_files.emplace_back(include_path.str().str(), provider.source_bytes);
      InterfaceSourceArtifact source;
      source.module = provider.sidecar.module;
      source.virtual_include_path = BuildInterfaceIncludePath(dependency_name);
      source.source_bytes = provider.source_bytes;
      source.declarations = provider.sidecar.declarations;
      source.dependencies = provider.sidecar.dependencies;
      dependency_sources.push_back(std::move(source));
    }
    if (!diagnostics.empty()) return nullptr;
    auto ast_arguments = target.ast_arguments;
    const auto mappings_before_runtime = virtual_files.size();
    bool complete_standard_headers=std::any_of(module.sidecar.declarations.begin(),module.sidecar.declarations.end(),HasCxxStandardLibraryIdentity);
    for(const auto &dependency:dependency_sources)
      complete_standard_headers |= std::any_of(dependency.declarations.begin(),dependency.declarations.end(),HasCxxStandardLibraryIdentity);
    AddRuntimeInterfaceFiles(virtual_files, ast_arguments,
        module.source_bytes.find("#include <objc3c/runtime/objc3_task.hpp>") !=
            std::string::npos,complete_standard_headers,
        module.source_bytes.find(kRuntimeCompletionInclude) != std::string::npos);
    for (std::size_t i = mappings_before_runtime; i < virtual_files.size(); ++i)
      if (!charge(usage.parser_input_bytes, virtual_files[i].second.size(), limits.parser_input_bytes, "parser runtime mapping byte"))
        return nullptr;
    ast_arguments.push_back("-iquote");
    ast_arguments.push_back(include_directory.empty() ? "." : include_directory.str().str());
    module.ast = clang::tooling::buildASTFromCodeWithArgs(
        module.source_bytes, ast_arguments,
        (include_directory.str() + "/" +
         BuildInterfaceIncludePath(module.sidecar.module.canonical_name))
            .str(),
        "clang-tool", std::make_shared<clang::PCHContainerOperations>(),
        clang::tooling::getClangStripDependencyFileAdjuster(), virtual_files,
        nullptr, llvm::vfs::createPhysicalFileSystem());
    if (!module.ast || module.ast->getDiagnostics().hasErrorOccurred()) {
      Add(diagnostics, "O3IFC137",
          "Clang rejected the generated interface source in the consumer language and target mode",
          module.sidecar.module.canonical_name);
      return nullptr;
    }
    module.import_diagnostics = new clang::TextDiagnosticBuffer;
    module.ast->getDiagnostics().setClient(module.import_diagnostics, true);
    auto regenerated = EmitSemanticInterface(
        module.ast->getASTContext(), module.sidecar.module.canonical_name,
        module.sidecar.module.package_identity, module.sidecar.dependencies,
        dependency_sources, module.sidecar.ownership_projection, {}, {}, &module.ast->getPreprocessor(),
        module.ast->getCodeGenOpts().getInlineAsmDialect());
    if (!regenerated.success || regenerated.source_bytes != module.source_bytes) {
      Add(diagnostics, regenerated.diagnostics.empty()
              ? "O3IFC138" : regenerated.diagnostics.front().code,
          regenerated.diagnostics.empty()
              ? "interface source is not the canonical Clang-emitted declaration set"
              : regenerated.diagnostics.front().message,
          module.sidecar.module.canonical_name);
      return nullptr;
    }
    auto regenerated_sidecar = DecodeSemanticInterfaceSidecar(
        regenerated.sidecar_json, regenerated.source_bytes,
        llvm::ArrayRef<llvm::StringRef>(kSupportedSemantics));
    if (regenerated_sidecar && !charge(usage.decoded_declarations,
          regenerated_sidecar->declarations.size(), limits.decoded_declarations,
          "decoded declaration replay work")) return nullptr;
    if (!regenerated_sidecar ||
        !SameIdentity(regenerated.identity, module.sidecar.module) ||
        BuildSemanticFingerprintInput(*regenerated_sidecar) !=
            BuildSemanticFingerprintInput(module.sidecar)) {
      if (!regenerated_sidecar) llvm::consumeError(regenerated_sidecar.takeError());
      Add(diagnostics, "O3IFC139",
          "parsed Clang declarations do not reproduce the sidecar type/effect identities",
          module.sidecar.module.canonical_name);
      return nullptr;
    }
  }

  std::vector<InterfaceDeclarationIdentity> visible_declarations;
  std::map<std::string, InterfaceDeclarationIdentity> by_stable_id;
  for (const auto &module : impl->modules) {
    if (module.input.direct_import)
      impl->direct_dependencies.push_back({
          module.sidecar.module, module.input.reexported, module.input.public_import});
  }
  // The root-visible set includes direct imports and only dependencies reached
  // through an explicitly re-exported edge. Private implementation dependencies
  // remain available to type reconstruction but do not enter collision checks.
  std::vector<std::string> visibility_worklist;
  for (const auto &module : impl->modules)
    if (module.input.direct_import) {
      impl->visible_modules.insert(module.sidecar.module.canonical_name);
      visibility_worklist.push_back(module.sidecar.module.canonical_name);
    }
  for (std::size_t cursor = 0; cursor < visibility_worklist.size(); ++cursor) {
    const auto current = module_index.at(visibility_worklist[cursor]);
    for (const auto &dependency : impl->modules[current].sidecar.dependencies) {
      if (!dependency.reexported || !dependency.public_import) continue;
      if (impl->visible_modules.insert(dependency.module.canonical_name).second)
        visibility_worklist.push_back(dependency.module.canonical_name);
    }
  }
  for (const auto &module : impl->modules) {
    for (const auto &decl : module.sidecar.declarations) {
      if (!IsGrantedSPI(decl, module.input.spi_groups))
        continue;
      const auto [it, inserted] = by_stable_id.emplace(decl.stable_id, decl);
      if (!inserted && !SameInterfaceDeclarationIdentity(it->second, decl)) {
        Add(diagnostics, "O3IFC132",
            "one declaration identity has conflicting canonical signatures across providers",
            decl.stable_id);
        return nullptr;
      }
      if (impl->visible_modules.count(module.sidecar.module.canonical_name))
        visible_declarations.push_back(decl);
    }
  }
  if (!CheckExportCollisions(visible_declarations,
                             target.allow_function_overloads, diagnostics))
    return nullptr;
  for (const auto &name : graph.topological_order) {
    const auto found = module_index.find(name);
    if (found == module_index.end()) {
      Add(diagnostics, "O3IFC140",
          "resolved dependency graph contains a module without a validated artifact", name);
      return nullptr;
    }
    impl->import_order.push_back(found->second);
  }
  std::sort(impl->direct_dependencies.begin(), impl->direct_dependencies.end(),
      [](const auto &a, const auto &b) {
        return a.module.canonical_name < b.module.canonical_name;
      });
  return std::unique_ptr<InterfaceImportSession>(
      new InterfaceImportSession(std::move(impl)));
}

InterfaceImportReport InterfaceImportSession::ImportInto(
    clang::ASTContext &target_context, clang::FileManager &target_file_manager,
    bool source_scoped_visibility,
    std::shared_ptr<clang::ASTImporterSharedState> shared_state,
    const StandardLibraryHeaderManifest *native_header_prelude,
    clang::Preprocessor *native_preprocessor,
    unsigned native_asm_dialect) {
  StandardLibraryHeaderCache standard_header_cache(&target_context,native_preprocessor);
  if(native_header_prelude)
    standard_header_cache.manifests.emplace(&target_context,*native_header_prelude);
  InterfaceImportReport report;
  if (!impl_) {
    Add(report.diagnostics, "O3IFC141", "import session was not prepared");
    return report;
  }
  for(const auto &module:impl_->modules)
    standard_header_cache.preprocessors.emplace(&module.ast->getASTContext(),&module.ast->getPreprocessor());
  const auto &language = target_context.getLangOpts();
  const auto runtime =
      (language.ObjC ? language.ObjCRuntime.getAsString() : "no-objc-runtime") +
      std::string(language.ObjCAutoRefCount ? ";arc"
                                            : ";manual-reference-counting");
  if (ReadInterfaceLanguageProfile(target_context,native_asm_dialect) !=
          impl_->target.language_profile ||
      runtime != impl_->target.runtime_abi ||
      target_context.getTargetInfo().getTriple().str() !=
          impl_->target.target_triple) {
    Add(report.diagnostics, "O3IFC135",
        "target AST language, standard, ownership, runtime, or target differs "
        "from the prepared import session");
    return report;
  }
  report.direct_dependencies = impl_->direct_dependencies;
  // Providers are checked in separate translation units. A consumer may load
  // several independently checked header sets, so its include closure can be
  // larger than any one provider's. Check every provider's actual header bytes
  // before importing declarations; never compare union-sized closure hashes as
  // though an additional standard include changed an existing declaration.
  std::map<const clang::ASTContext *, StandardLibraryHeaderManifest> standard_manifests;
  if(native_header_prelude)standard_manifests.emplace(&target_context,*native_header_prelude);
  auto manifest = [&](const clang::ASTContext &context) -> const StandardLibraryHeaderManifest & {
    auto [entry, inserted] = standard_manifests.try_emplace(&context);
    if (inserted) entry->second = ReadStandardLibraryHeaderManifest(context);
    return entry->second;
  };
  auto matching_headers = [&](const clang::ASTContext &provider,
                              const clang::ASTContext &consumer) {
    const auto &expected = manifest(provider);
    const auto &actual = manifest(consumer);
    return MatchesStandardLibraryHeaderManifest(expected,actual);
  };
  for (const auto &module : impl_->modules)
    if (std::any_of(module.sidecar.declarations.begin(), module.sidecar.declarations.end(),
                    HasCxxStandardLibraryIdentity) &&
        !matching_headers(module.ast->getASTContext(), target_context)) {
      Add(report.diagnostics, "O3IFC183",
          "consumer standard-library headers differ from the checked provider headers",
          module.sidecar.module.canonical_name);
      return report;
    }
  auto same_checked_declaration = [&](const InterfaceDeclarationIdentity &expected,
                                      InterfaceDeclarationIdentity &actual,
                                      const clang::ASTContext &provider,
                                      const clang::ASTContext &consumer) {
    if (HasCxxStandardLibraryIdentity(expected)) {
      std::vector<std::string> expected_headers, actual_headers;
      if (!HasCxxStandardLibraryIdentity(actual) ||
          !ReadCxxStandardLibraryHeaders(expected, expected_headers) ||
          !ReadCxxStandardLibraryHeaders(actual, actual_headers) ||
          !matching_headers(provider, consumer)) return false;
      auto contract = [](const std::string &text) {
        const auto begin = text.find(kCxxStandardLibraryMarker);
        return std::pair(begin, text.find("];", begin) + 2);
      };
      const auto [expected_begin, expected_end] = contract(expected.canonical_type_identity);
      const auto [actual_begin, actual_end] = contract(actual.canonical_type_identity);
      actual.canonical_type_identity.replace(actual_begin, actual_end - actual_begin,
          expected.canonical_type_identity, expected_begin, expected_end - expected_begin);
    }
    return SameInterfaceDeclarationIdentity(expected, actual);
  };
  StandardHeaderDeclarations native_headers(target_context);
  if(!standard_manifests.empty())native_headers.TraverseDecl(target_context.getTranslationUnitDecl());
  report.visible_module_names.assign(impl_->visible_modules.begin(),
                                     impl_->visible_modules.end());
  for (auto index : impl_->import_order)
    report.resolved_modules.push_back(impl_->modules[index].sidecar.module);
  // The importer lookup table retains hidden dependency declarations across
  // source-directed sessions without exposing them to consumer Sema lookup.
  if (!shared_state)
    shared_state = std::make_shared<clang::ASTImporterSharedState>(
        *target_context.getTranslationUnitDecl());
  NamedDeclarationSnapshot preexisting;
  preexisting.TraverseDecl(target_context.getTranslationUnitDecl());
  FunctionDefinitionSnapshot existing_definitions;
  existing_definitions.TraverseDecl(target_context.getTranslationUnitDecl());
  std::set<std::string> recorded_ids;
  std::map<std::string,std::map<std::string,clang::NamedDecl *>> admitted_dependencies;
  std::vector<clang::NamedDecl *> auxiliary_definitions;
  std::vector<std::unique_ptr<clang::ASTImporter>> importers;
  for (auto index : impl_->import_order) {
    auto &module = impl_->modules[index];
    // Keep canonical origins as FileEntries in the consumer. ASTImporter's
    // buffer-only fallback loses the filename needed by native C typedef USRs
    // and by the owning-source boundary for imported declarations.
    auto &source_manager = module.ast->getSourceManager();
    for (unsigned i = 0; i < source_manager.local_sloc_entry_size(); ++i) {
      const auto &entry = source_manager.getLocalSLocEntry(i);
      if (!entry.isFile()) continue;
      const auto &cache = entry.getFile().getContentCache();
      if (!cache.OrigEntry ||
          !cache.OrigEntry->getName().ends_with(".objc3i"))
        continue;
      auto buffer = cache.getBufferOrNone(module.ast->getDiagnostics(),
                                           module.ast->getFileManager(), {});
      if (!buffer) {
        Add(report.diagnostics, "O3IFC143",
            "canonical interface source buffer is unavailable",
            module.sidecar.module.canonical_name);
        return report;
      }
      auto file = target_file_manager.getVirtualFileRef(
          cache.OrigEntry->getName(), buffer->getBufferSize(), 0);
      target_context.getSourceManager().overrideFileContents(
          file, llvm::MemoryBuffer::getMemBufferCopy(
                    buffer->getBuffer(), cache.OrigEntry->getName()));
    }
    std::set<std::string> expected_ids;
    for (const auto &identity : module.sidecar.declarations)
      expected_ids.insert(identity.stable_id);
    auto importer = std::make_unique<DefinitionTrackingImporter>(
        target_context, target_file_manager,
        module.ast->getASTContext(), module.ast->getFileManager(),
        /*MinimalImport=*/false, shared_state);
    importer->Existing=&existing_definitions.Definitions;
    importer->ExistingVariables=&existing_definitions.Variables;
    SeedCompilerBuiltinDeclarations(*importer,module.ast->getASTContext(),target_context);
    if(std::any_of(module.sidecar.declarations.begin(),module.sidecar.declarations.end(),HasCxxStandardLibraryIdentity))
      SeedStandardHeaderDeclarations(*importer,module.ast->getASTContext(),target_context,native_headers,importer->Definitions);
    auto *from_tu = module.ast->getASTContext().getTranslationUnitDecl();
    // Use the importer's actual source-to-target mappings. A matching USR in
    // another module or in the consumer does not prove this export imported.
    ExportedDeclarationCollector exported(module.ast->getASTContext(), expected_ids);
    exported.TraverseDecl(from_tu);
    if (exported.Declarations.size() != expected_ids.size()) {
      Add(report.diagnostics, "O3IFC144",
          "the canonical source has no declaration for every sidecar export identity",
          module.sidecar.module.canonical_name);
      return report;
    }
    std::set<std::string> dependency_names;
    std::vector<std::string> dependency_work;
    for(const auto &dependency:module.sidecar.dependencies)
      dependency_work.push_back(dependency.module.canonical_name);
    for(std::size_t cursor=0;cursor<dependency_work.size();++cursor) {
      const auto name=dependency_work[cursor];
      if(!dependency_names.insert(name).second)continue;
      const auto provider=std::find_if(impl_->modules.begin(),impl_->modules.end(),
          [&](const auto &candidate){return candidate.sidecar.module.canonical_name==name;});
      if(provider==impl_->modules.end())continue; // Prepare already validates the lock graph.
      for(const auto &nested:provider->sidecar.dependencies)
        dependency_work.push_back(nested.module.canonical_name);
      const auto admitted=admitted_dependencies.find(name);
      if(admitted==admitted_dependencies.end())continue;
      std::set<std::string> ids;
      for(const auto &[id,target]:admitted->second)ids.insert(id);
      ExportedDeclarationCollector included(module.ast->getASTContext(),ids,/*main_file_only=*/false);
      included.TraverseDecl(from_tu);
      for(const auto &expected:provider->sidecar.declarations) {
        const auto target=admitted->second.find(expected.stable_id);
        const auto source=included.Declarations.find(expected.stable_id);
        if(target==admitted->second.end() || source==included.Declarations.end())continue;
        InterfaceDeclarationIdentity actual;
        if(!ReadInterfaceDeclarationIdentity(source->second,module.ast->getASTContext(),actual) ||
            !same_checked_declaration(expected, actual, provider->ast->getASTContext(), module.ast->getASTContext())) {
          Add(report.diagnostics,"O3IFC144",
              "included dependency differs from its admitted declaration identity",expected.stable_id);
          return report;
        }
        MapAdmittedDependencyDeclaration(*importer,source->second,target->second);
      }
    }
    for (const auto &expected : module.sidecar.declarations) {
      if (!IsGrantedSPI(expected, module.input.spi_groups))
        continue;
      auto imported = importer->Import(exported.Declarations.at(expected.stable_id));
      if (!imported) {
        std::string reason=llvm::toString(imported.takeError());
        if(module.import_diagnostics) {
          unsigned remaining=12;
          auto append=[&](auto begin,auto end) {
            for(const auto &diagnostic:llvm::make_range(begin,end)) {
              if(!remaining)break;
              --remaining;reason+="; "+diagnostic.second;
            }
          };
          append(module.import_diagnostics->err_begin(),module.import_diagnostics->err_end());
          append(module.import_diagnostics->warn_begin(),module.import_diagnostics->warn_end());
          append(module.import_diagnostics->note_begin(),module.import_diagnostics->note_end());
        }
        Add(report.diagnostics, "O3IFC142",
            ModuleImportFailure(module.sidecar.module,
                llvm::Twine("could not import exported declaration '") +
                    expected.qualified_name + "': " + reason), expected.stable_id);
        return report;
      }
      if (HasCxxClassSpecializationIdentity(expected)) {
        const auto *pattern=llvm::dyn_cast<clang::ClassTemplateDecl>(exported.Declarations.at(expected.stable_id));
        if (!pattern) return report;
        llvm::SmallVector<clang::ClassTemplateSpecializationDecl *,4> specializations;
        for (auto *specialization:pattern->specializations())
          if (specialization->getSpecializationKind()==clang::TSK_ExplicitSpecialization)
            specializations.push_back(specialization);
        llvm::SmallVector<clang::ClassTemplatePartialSpecializationDecl *,4> partials;
        pattern->getPartialSpecializations(partials);
        specializations.append(partials.begin(),partials.end());
        for (auto *specialization:specializations) {
          if (auto *definition=specialization->getDefinition())
            specialization=llvm::cast<clang::ClassTemplateSpecializationDecl>(definition);
          auto imported_specialization=importer->Import(specialization);
          if (!imported_specialization) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_specialization.takeError()),expected.stable_id);
            return report;
          }
        }
      }
      if (HasCxxVariablePartialSpecializationIdentity(expected)) {
        const auto *pattern=llvm::dyn_cast<clang::VarTemplateDecl>(exported.Declarations.at(expected.stable_id));
        if (!pattern) return report;
        llvm::SmallVector<clang::VarTemplatePartialSpecializationDecl *,4> partials;
        pattern->getPartialSpecializations(partials);
        for (auto *partial:partials) {
          if (auto *definition=partial->getDefinition())
            partial=llvm::cast<clang::VarTemplatePartialSpecializationDecl>(definition);
          auto imported_partial=importer->Import(partial);
          if (!imported_partial) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_partial.takeError()),expected.stable_id);
            return report;
          }
        }
      }
      if (HasCxxClosedParentPatternIdentity(expected))
        for (auto *pattern:ReadClosedParentPatterns(exported.Declarations.at(expected.stable_id))) {
          auto imported_pattern=importer->Import(pattern);
          if (!imported_pattern) {
            Add(report.diagnostics,"O3IFC142",
                "could not import closed-parent pattern '"+pattern->getQualifiedNameAsString()+
                    "': "+llvm::toString(imported_pattern.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxClosedParentMemberIdentity(expected))
        for (auto *member:ReadClosedParentMemberSpecializations(exported.Declarations.at(expected.stable_id))) {
          auto imported_member=importer->Import(member);
          if (!imported_member) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_member.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxDependentMemberPartialIdentity(expected))
        for (auto *partial:ReadDependentMemberPartials(exported.Declarations.at(expected.stable_id))) {
          auto imported_partial=importer->Import(partial);
          if (!imported_partial) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_partial.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxConcreteMemberVariableSpecializationIdentity(expected))
        for (auto *specialization:ReadConcreteMemberVariableSpecializations(exported.Declarations.at(expected.stable_id))) {
          auto imported_specialization=importer->Import(specialization);
          if (!imported_specialization) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_specialization.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxConcreteMemberFunctionSpecializationIdentity(expected))
        for (auto *specialization:ReadConcreteMemberFunctionSpecializations(exported.Declarations.at(expected.stable_id))) {
          auto imported_specialization=importer->Import(specialization);
          if (!imported_specialization) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_specialization.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxConcreteMemberClassSpecializationIdentity(expected))
        for (auto *specialization:ReadConcreteMemberClassSpecializations(exported.Declarations.at(expected.stable_id))) {
          auto imported_specialization=importer->Import(specialization);
          if (!imported_specialization) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_specialization.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxDetachedNestedTemplateIdentity(expected))
        for (auto *definition:ReadDetachedNestedTemplateDefinitions(exported.Declarations.at(expected.stable_id))) {
          auto imported_definition=importer->Import(definition);
          if (!imported_definition) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_definition.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxDetachedStaticDataTemplateIdentity(expected))
        for (auto *definition:ReadDetachedStaticDataTemplateDefinitions(exported.Declarations.at(expected.stable_id))) {
          auto imported_definition=importer->Import(definition);
          if (!imported_definition) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_definition.takeError()),expected.stable_id);
            return report;
          }
        }
      if (HasCxxDetachedCallableTemplateIdentity(expected))
        for (auto *definition:ReadDetachedCallableTemplateDefinitions(exported.Declarations.at(expected.stable_id))) {
          auto imported_definition=importer->Import(definition);
          if (!imported_definition) {
            Add(report.diagnostics,"O3IFC142",llvm::toString(imported_definition.takeError()),expected.stable_id);
            return report;
          }
        }
      auto *named = llvm::dyn_cast_or_null<clang::NamedDecl>(*imported);
      if (!named || &named->getASTContext() != &target_context) {
        Add(report.diagnostics, "O3IFC143",
            "ASTImporter did not produce a declaration owned by the consumer ASTContext",
            expected.stable_id);
        return report;
      }
      InterfaceDeclarationIdentity actual;
      if (!ReadInterfaceDeclarationIdentity(named, target_context, actual) ||
          !same_checked_declaration(expected, actual, module.ast->getASTContext(), target_context)) {
        Add(report.diagnostics, "O3IFC144",
            "ASTImporter changed an exported declaration's canonical type, "
            "layout, or effects: " +
                expected.canonical_type_identity + " -> " +
                actual.canonical_type_identity,
            expected.stable_id);
        return report;
      }
      admitted_dependencies[module.sidecar.module.canonical_name].emplace(actual.stable_id,named);
      if (recorded_ids.insert(actual.stable_id).second)
        report.imported_declarations.push_back(std::move(actual));
      if (auto *function = llvm::dyn_cast<clang::FunctionDecl>(named);
          function && function->isInlined()) {
        if (auto *definition = function->getDefinition();
            definition && definition->doesThisDeclarationHaveABody())
          report.inline_definitions.push_back(definition);
      }
      if (auto *variable = llvm::dyn_cast<clang::VarDecl>(named);
          variable && variable->isInline())
        if (auto *definition = variable->getDefinition())
          report.inline_definitions.push_back(definition);
      if (IsTranslationUnitLookupDeclaration(named) || llvm::isa<clang::ObjCMethodDecl,clang::ObjCPropertyDecl>(named)) {
        report.declarations_by_module[module.sidecar.module.canonical_name]
            .push_back(named);
        if (!source_scoped_visibility &&
            impl_->visible_modules.count(module.sidecar.module.canonical_name) &&
            std::find(report.visible_lookup_declarations.begin(),
                      report.visible_lookup_declarations.end(), named) ==
                report.visible_lookup_declarations.end())
          report.visible_lookup_declarations.push_back(named);
      }
    }
    if(!ImportNativeCxxLoweringHooks(*importer,module.ast->getASTContext(),report,
                                        module.sidecar.module.canonical_name))return report;
    report.dependency_order.push_back(module.sidecar.module.canonical_name);
    auxiliary_definitions.insert(auxiliary_definitions.end(),
        importer->Definitions.begin(),importer->Definitions.end());
    importers.push_back(std::move(importer));
  }
  // Dependencies required only to spell a visible provider's public types
  // remain alive in AST nodes but are removed from TU lookup when they are
  // neither directly imported nor re-exported to this consumer.
  std::set<std::string> hidden_ids;
  std::set<std::string> visible_ids;
  std::set<std::string> hidden_namespace_ids;
  std::set<std::string> visible_namespace_ids;
  for (const auto &module : impl_->modules) {
    for (const auto &identity : module.sidecar.declarations) {
      auto &destination =
          !source_scoped_visibility &&
                  impl_->visible_modules.count(
                      module.sidecar.module.canonical_name) &&
                  IsGrantedSPI(identity, module.input.spi_groups)
              ? visible_ids
              : hidden_ids;
      destination.insert(identity.stable_id);
      auto &namespace_destination =
          impl_->visible_modules.count(module.sidecar.module.canonical_name) &&
                  IsGrantedSPI(identity, module.input.spi_groups)
              ? visible_namespace_ids : hidden_namespace_ids;
      namespace_destination.insert(identity.stable_id);
    }
  }
  for (const auto &id : visible_namespace_ids) hidden_namespace_ids.erase(id);
  for (const auto &id : visible_ids) hidden_ids.erase(id);
  auto *target_tu = target_context.getTranslationUnitDecl();
  // Keep the lexical declarations and redeclaration chains intact. Imported
  // C++ forward declarations can share a lookup entry with a later definition;
  // removeDecl would erase that entry before removing the other redeclaration.
  // Visibility is controlled only by lookup, including transparent enum
  // constants.
  auto *lookup = target_tu->buildLookup();
  NamedDeclarationSnapshot all_declarations;
  all_declarations.TraverseDecl(target_tu);
  std::vector<clang::NamedDecl *> hide;
  for (auto *named : all_declarations.Declarations) {
    if (named->isImplicit() || preexisting.Declarations.count(named) ||
        !IsTranslationUnitLookupDeclaration(named))
      continue;
    const auto stable_id = ReadInterfaceDeclarationStableId(named);
    if (!stable_id.empty() && hidden_ids.count(stable_id))
      hide.push_back(named);
  }
  for (auto *decl : hide) {
    if (lookup) {
      auto found = lookup->find(decl->getDeclName());
      if (found != lookup->end() && !found->second.isNull()) {
        const auto entries = found->second.getLookupResult();
        if (std::find(entries.begin(), entries.end(), decl) != entries.end())
          found->second.remove(decl);
      }
    }
  }

  // Importing a namespace recursively imports its contents. Its public name
  // must not expose ungranted SPI or members of a private dependency. Keep
  // lexical declarations for ABI/type references and control namespace lookup.
  // A later direct import or SPI grant can promote a previously hidden member.
  for (auto *named : all_declarations.Declarations) {
    // Only the FunctionTemplateDecl participates in ordinary lookup. Its
    // underlying function shares its USR but is not a second overload.
    if (const auto *function = llvm::dyn_cast<clang::FunctionDecl>(named);
        function && (function->getDescribedFunctionTemplate() || function->getPrimaryTemplate())) continue;
    if (const auto *alias = llvm::dyn_cast<clang::TypeAliasDecl>(named);
        alias && alias->getDescribedAliasTemplate()) continue;
    if (const auto *variable=llvm::dyn_cast<clang::VarDecl>(named);
        variable && (variable->getDescribedVarTemplate() || llvm::isa<clang::VarTemplateSpecializationDecl>(variable))) continue;
    if (const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(named);
        record && (record->getDescribedClassTemplate() || llvm::isa<clang::ClassTemplateSpecializationDecl>(record))) continue;
    if (named->isImplicit() || (!named->getIdentifier() && !llvm::isa<clang::UsingDirectiveDecl>(named))) continue;
    auto *scope = named->getDeclContext();
    while (scope && scope->isTransparentContext()) scope=scope->getParent();
    if (!scope || !scope->isNamespace()) continue;
    scope=scope->getPrimaryContext();
    const auto id = ReadInterfaceDeclarationStableId(named);
    if (id.empty()) continue;
    auto *table=scope->buildLookup();
    auto found=table ? table->find(named->getDeclName()) : clang::StoredDeclsMap::iterator();
    if (visible_namespace_ids.count(id)) {
      bool present=false;
      if (table && found!=table->end() && !found->second.isNull())
        for (auto *entry : found->second.getLookupResult())
          present |= entry->getCanonicalDecl()==named->getCanonicalDecl();
      if (!present) scope->makeDeclVisibleInContext(named);
    } else if (!preexisting.Declarations.count(named) && hidden_namespace_ids.count(id) &&
               table && found!=table->end() && !found->second.isNull()) {
      const auto entries=found->second.getLookupResult();
      if (std::find(entries.begin(),entries.end(),named)!=entries.end())
        found->second.remove(named);
    }
  }
  const auto &manager = target_context.getSourceManager();
  std::stable_sort(report.inline_definitions.begin(), report.inline_definitions.end(),
      [&](const auto *left, const auto *right) {
        return manager.isBeforeInTranslationUnit(left->getLocation(), right->getLocation());
      });
  // Header/template instantiations can have independent SourceManager roots.
  // Keep their dependency import order instead of comparing unrelated roots.
  report.inline_definitions.insert(report.inline_definitions.begin(),
      auxiliary_definitions.begin(),auxiliary_definitions.end());
  std::set<const clang::Decl *> registered_definitions;
  std::erase_if(report.inline_definitions, [&](const auto *declaration) {
    return !registered_definitions.insert(declaration->getCanonicalDecl()).second;
  });
  if(native_preprocessor)for(auto index:impl_->import_order) {
    const auto guard=ReadCanonicalInterfaceIncludeGuard(impl_->modules[index].source_bytes);
    if(guard.empty())continue;
    auto *identifier=native_preprocessor->getIdentifierInfo(guard);
    if(native_preprocessor->isMacroDefined(identifier))continue;
    auto *macro=native_preprocessor->AllocateMacroInfo(clang::SourceLocation());
    native_preprocessor->appendDefMacroDirective(identifier,macro);
  }
  report.success = true;
  return report;
}

bool InterfaceImportSession::RequiresCoroutineHeader() const {
  if (!impl_) return false;
  return std::any_of(impl_->modules.begin(), impl_->modules.end(), [](const auto &module) {
    return std::find(module.sidecar.required_semantics.begin(),module.sidecar.required_semantics.end(),
                     kCxxCoroutineBodySemantic)!=module.sidecar.required_semantics.end() ||
        std::find(module.sidecar.required_semantics.begin(),module.sidecar.required_semantics.end(),
                     kCxxStandardCoroutineSemantic)!=module.sidecar.required_semantics.end();
  });
}

std::vector<std::string> InterfaceImportSession::StandardLibraryHeaders() const {
  std::set<std::string> result;
  if(impl_)for(const auto &module:impl_->modules)for(const auto &declaration:module.sidecar.declarations) {
    std::vector<std::string> headers;
    if(ReadCxxStandardLibraryHeaders(declaration,headers))result.insert(headers.begin(),headers.end());
  }
  return {result.begin(),result.end()};
}

bool InterfaceImportSession::RequiresTaskHeader() const {
  if (!impl_) return false;
  return std::any_of(impl_->modules.begin(), impl_->modules.end(), [](const auto &module) {
    return module.source_bytes.find("#include <objc3c/runtime/objc3_task.hpp>") !=
           std::string::npos;
  });
}

bool InterfaceImportSession::RequiresCompletionHeader() const {
  if (!impl_) return false;
  return std::any_of(impl_->modules.begin(), impl_->modules.end(), [](const auto &module) {
    return llvm::is_contained(module.sidecar.required_semantics, RuntimeCompletionSemantic());
  });
}

bool InterfaceImportSession::RequiresKeyPathHeader() const {
  if (!impl_) return false;
  return std::any_of(impl_->modules.begin(), impl_->modules.end(), [](const auto &module) {
    return std::find(module.sidecar.required_semantics.begin(),
        module.sidecar.required_semantics.end(), "objc3.typed-keypaths.v2") !=
        module.sidecar.required_semantics.end();
  });
}

bool InterfaceImportSession::RequiresRuntimeHeader() const {
  if (!impl_) return false;
  return std::any_of(impl_->modules.begin(), impl_->modules.end(), [](const auto &module) {
    return std::find(module.sidecar.required_semantics.begin(),
        module.sidecar.required_semantics.end(), RuntimeInterfaceSemantic()) !=
        module.sidecar.required_semantics.end();
  });
}

std::vector<InterfaceSourceArtifact>
InterfaceImportSession::GetSourceArtifacts() const {
  std::vector<InterfaceSourceArtifact> result;
  if (!impl_) return result;
  result.reserve(impl_->import_order.size());
  for (auto index : impl_->import_order) {
    const auto &module = impl_->modules[index];
    InterfaceSourceArtifact source;
    source.module = module.sidecar.module;
    source.virtual_include_path = BuildInterfaceIncludePath(
        module.sidecar.module.canonical_name);
    source.source_bytes = module.source_bytes;
    source.declarations = module.sidecar.declarations;
    source.dependencies = module.sidecar.dependencies;
    result.push_back(std::move(source));
  }
  return result;
}

} // namespace objc3::clang_foundation
