#include "standard_coroutine_types.h"
#include "clang_foundation/interface_emitter.h"
#include "clang_foundation/ast_effect_identity.h"
#include "clang_foundation/native_contract_identity.h"
#include "clang_foundation/interface_module_resolver.h"
#include "clang_foundation/module_names.h"
#include "clang_foundation/runtime_interface_types.h"

#include <algorithm>
#include <cstdint>
#include <map>
#include <set>
#include <string>
#include <tuple>
#include <type_traits>
#include <utility>
#include <vector>

#include "clang_foundation/interface_codec.h"
#include "clang/AST/ASTContext.h"
#include "clang/AST/APValue.h"
#include "clang/AST/Attr.h"
#include "clang/AST/Decl.h"
#include "clang/AST/DeclCXX.h"
#include "clang/AST/ExprCXX.h"
#include "clang/AST/ExprObjC.h"
#include "clang/AST/DeclFriend.h"
#include "clang/AST/DeclObjC.h"
#include "clang/AST/StmtObjC.h"
#include "clang/AST/DeclTemplate.h"
#include "clang/AST/ObjC3Async.h"
#include "clang/AST/ObjC3ResourceTypes.h"
#include "clang/AST/PrettyPrinter.h"
#include "clang/AST/RecordLayout.h"
#include "clang/AST/DynamicRecursiveASTVisitor.h"
#include "clang/AST/Type.h"
#include "clang/Basic/LangOptions.h"
#include "clang/Basic/LangStandard.h"
#include "clang/Basic/ObjC3Foundation.h"
#include "clang/Basic/SourceManager.h"
#include "clang/Basic/TargetInfo.h"
#include "clang/Basic/TargetOptions.h"
#include "llvm/ADT/APFloat.h"
#include "clang/Tooling/Tooling.h"
#include "clang/UnifiedSymbolResolution/USRGeneration.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/ScopeExit.h"
#include "llvm/Support/Error.h"
#include "llvm/Support/SHA256.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/VirtualFileSystem.h"
#include "llvm/Support/raw_ostream.h"

#include "clang_foundation/interface_emission_internal.h"

namespace objc3::clang_foundation {
namespace emission_detail {

class LambdaExpressionFinder final : public clang::DynamicRecursiveASTVisitor {
public:
  bool VisitLambdaExpr(clang::LambdaExpr *expression) override { found = true;generic |= expression->isGenericLambda();return true; }
  bool found = false;
  bool generic = false;
};
bool ContainsLambda(const clang::Stmt *statement) {
  if (!statement) return false;
  LambdaExpressionFinder finder; finder.TraverseStmt(const_cast<clang::Stmt *>(statement));
  return finder.found;
}
template <class Predicate>
bool HasPublishedExpression(const clang::NamedDecl *declaration, const Predicate &contains) {
  auto Contains = [&](const clang::Stmt *statement) {
    if constexpr (std::is_invocable_v<Predicate, const clang::Stmt *, const clang::NamedDecl *>)
      return contains(statement, declaration);
    else return contains(statement);
  };
  for (const auto *member:ClosedParentMemberSpecializations(declaration))
    if (HasPublishedExpression(member,contains)) return true;
  for (const auto *pattern:ClosedParentPatterns(declaration))
    if (HasPublishedExpression(pattern,contains)) return true;
  if (const auto *pattern = llvm::dyn_cast<clang::ClassTemplateDecl>(declaration)) {
    const auto *record=pattern->getTemplatedDecl();
    if (const auto *definition=record->getDefinition()) record=definition;
    for (const auto *member : record->decls())
      if (const auto *named = llvm::dyn_cast<clang::NamedDecl>(member))
        if (HasPublishedExpression(named, contains)) return true;
    for (const auto *specialization:PublishedClassSpecializations(pattern))
      if (HasPublishedExpression(specialization,contains)) return true;
    return false;
  }
  if (const auto *pattern = llvm::dyn_cast<clang::FunctionTemplateDecl>(declaration))
    return HasPublishedExpression(pattern->getTemplatedDecl(), contains);
  if (const auto *pattern = llvm::dyn_cast<clang::VarTemplateDecl>(declaration)) {
    for (const auto *partial:PublishedVariablePartials(pattern))
      if (HasPublishedExpression(partial,contains)) return true;
    return HasPublishedExpression(pattern->getTemplatedDecl(), contains);
  }
  if (const auto *function = llvm::dyn_cast<clang::FunctionDecl>(declaration)) {
    for (const auto *parameter : function->getMostRecentDecl()->parameters())
      if (const auto *expression = WrittenDefaultArgument(parameter);
          expression && Contains(expression)) return true;
    if (PublishesFunctionBody(function))
      if (const auto *definition = function->getDefinition()) {
        if (Contains(definition->getBody())) return true;
        if (const auto *constructor = llvm::dyn_cast<clang::CXXConstructorDecl>(definition))
          for (const auto *initializer : constructor->inits())
            if (initializer->isWritten() && Contains(initializer->getInit())) return true;
      }
  }
  if (const auto *field = llvm::dyn_cast<clang::FieldDecl>(declaration);
      field && field->hasInClassInitializer()) return Contains(field->getInClassInitializer());
  if (const auto *variable = llvm::dyn_cast<clang::VarDecl>(declaration);
      PublishesVariableInitializer(variable)) {
    if (const auto *definition=variable->getDefinition()) variable=definition;
    if (variable->hasInit()) return Contains(variable->getInit());
  }
  for (const auto *specialization:ConcreteMemberFunctionSpecializations(declaration))
    if (specialization->isInlined() && HasPublishedExpression(specialization,contains)) return true;
  for (const auto *specialization:ConcreteMemberVariableSpecializations(declaration))
    if (HasPublishedExpression(specialization,contains)) return true;
  if (const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(declaration);
      record && record->getDefinition())
    for (const auto *member : record->getDefinition()->decls()) {
      if (member->isImplicit()) continue;
      const clang::NamedDecl *named = llvm::dyn_cast<clang::NamedDecl>(member);
      if (const auto *friend_decl = llvm::dyn_cast<clang::FriendDecl>(member)) {
        named = friend_decl->getFriendDecl();
        // A class-template friendship declares a dependency, not a copy of
        // that template's bodies inside this record's publication context.
        if(!llvm::isa_and_nonnull<clang::FunctionDecl,clang::FunctionTemplateDecl>(named))continue;
      }
      if (named && llvm::isa<clang::FieldDecl, clang::FunctionDecl, clang::VarDecl, clang::CXXRecordDecl, clang::TemplateDecl>(named) &&
          HasPublishedExpression(named, contains)) return true;
    }
  return false;
}
bool HasDeclarationBorrowedUnionStorage(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration) || declaration->getASTContext().getLangOpts().ObjC3Profile!=3)return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Unions : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      void inspect(clang::QualType type) {
        if(type.isNull())return;
        while(const auto *array=type->getAsArrayTypeUnsafe())type=array->getElementType();
        if(const auto *record=type->getAsRecordDecl())found|=record->isUnion();
      }
      bool VisitExpr(clang::Expr *expression) override {inspect(expression->getType());return true;}
      bool VisitVarDecl(clang::VarDecl *variable) override {inspect(variable->getType());return true;}
      bool VisitMemberExpr(clang::MemberExpr *expression) override {
        if(const auto *field=llvm::dyn_cast<clang::FieldDecl>(expression->getMemberDecl()))found|=field->getParent()->isUnion();
        return true;
      }
    } unions;
    unions.TraverseStmt(const_cast<clang::Stmt *>(statement));return unions.found;
  });
}

bool HasDeclarationBorrowedResultProof(const clang::NamedDecl *declaration) {
  if (llvm::isa<clang::NamespaceDecl>(declaration)) return false;
  return HasPublishedExpression(declaration, [](const clang::Stmt *, const clang::NamedDecl *owner) {
    return owner->hasAttr<clang::ObjCReturnsBorrowedAttr>();
  });
}

bool HasDeclarationNativeControlFlow(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Control:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitStmt(clang::Stmt *node) override {
        found|=llvm::isa<clang::AttributedStmt,clang::GCCAsmStmt,
            clang::LabelStmt,clang::GotoStmt,clang::IndirectGotoStmt,
            clang::AddrLabelExpr>(node);return true;
      }
    } control;
    control.TraverseStmt(const_cast<clang::Stmt *>(statement));return control.found;
  });
}

bool HasDeclarationConstantEvaluationControl(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Branches:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitIfStmt(clang::IfStmt *branch) override {
        found|=branch->isConstexpr() || branch->isConsteval();return true;
      }
    } branches;
    branches.TraverseStmt(const_cast<clang::Stmt *>(statement));return branches.found;
  });
}

bool HasDeclarationManualFamilyCallProof(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  const bool mrc=!declaration->getASTContext().getLangOpts().ObjCAutoRefCount;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Calls:clang::DynamicRecursiveASTVisitor {
      const clang::ASTContext &context;bool mrc,found=false;
      Calls(const clang::ASTContext &context,bool mrc):context(context),mrc(mrc){}
      bool VisitCallExpr(clang::CallExpr *call) override {
        if(clang::getObjC3FamilyOperation(call->getDirectCallee()))found=true;
        for(const auto *argument:call->arguments())
          found|=clang::getObjC3RetainableFamily(context,argument->getType())!=nullptr ||
              clang::getObjC3RetainableFamily(context,argument->IgnoreParenImpCasts()->getType())!=nullptr;
        return true;
      }
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        if(mrc && message->getReceiverKind()==clang::ObjCMessageExpr::Instance) {
          const auto family=message->getMethodFamily();
          found|=family==clang::OMF_retain || family==clang::OMF_release || family==clang::OMF_autorelease;
        }
        return true;
      }
    } calls(declaration->getASTContext(),mrc);
    calls.TraverseStmt(const_cast<clang::Stmt *>(statement));return calls.found;
  });
}

bool HasDeclarationCxxBaseAdjustment(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Adjustments:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCastExpr(clang::CastExpr *expression) override {found|=expression->path_size()!=0;return true;}
    } adjustments;
    adjustments.TraverseStmt(const_cast<clang::Stmt *>(statement));return adjustments.found;
  });
}

bool HasDeclarationCxxSpecialMemberSelection(const clang::NamedDecl *declaration) {
  if(!declaration->getASTContext().getLangOpts().CPlusPlus ||
      llvm::isa<clang::NamespaceDecl>(declaration))return false;
  struct Selection:clang::DynamicRecursiveASTVisitor {
    bool found=false;
    void inspect(const clang::CXXRecordDecl *record) {
      if(!record || !record->hasDefinition())return;
      unsigned destructors=0;
      for(const auto *method:record->getDefinition()->methods()) {
        found|=method->isIneligibleOrNotSelected();
        destructors+=llvm::isa<clang::CXXDestructorDecl>(method);
      }
      found|=destructors>1;
    }
    bool VisitCXXRecordDecl(clang::CXXRecordDecl *record) override {inspect(record);return true;}
    bool VisitRecordType(clang::RecordType *type) override {inspect(llvm::dyn_cast<clang::CXXRecordDecl>(type->getDecl()));return true;}
    bool VisitFunctionDecl(clang::FunctionDecl *function) override {found|=function->isIneligibleOrNotSelected();return true;}
  } selection;
  selection.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));return selection.found;
}

bool HasDeclarationNativeCxxAsync(const clang::NamedDecl *declaration) {
  if(!declaration->getASTContext().getLangOpts().CPlusPlus ||
      llvm::isa<clang::NamespaceDecl>(declaration))return false;
  const bool published_body=HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Body:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCoroutineBodyStmt(clang::CoroutineBodyStmt *) override {found=true;return true;}
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        const auto *method=message->getMethodDecl();
        const auto *type=method ? clang::getObjC3CallableFunctionType(method) : nullptr;
        found|=type && type->getObjC3FunctionEffects().Async;return true;
      }
    } body;
    body.TraverseStmt(const_cast<clang::Stmt *>(statement));return body.found;
  });
  if(published_body)return true;
  struct Signature:clang::DynamicRecursiveASTVisitor {
    bool found=false;
    bool TraverseStmt(clang::Stmt *) override {return true;}
    bool VisitObjCMethodDecl(clang::ObjCMethodDecl *method) override {
      const auto *type=clang::getObjC3CallableFunctionType(method);
      found|=type && type->getObjC3FunctionEffects().Async;return true;
    }
    bool VisitFunctionProtoType(clang::FunctionProtoType *type) override {
      found|=type->getObjC3FunctionEffects().Async;return true;
    }
  } signature;
  signature.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));return signature.found;
}

bool HasDeclarationVirtualCall(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Calls:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCXXMemberCallExpr(clang::CXXMemberCallExpr *call) override {
        const auto *method=call->getMethodDecl();found|=method && method->isVirtual();return true;
      }
    } calls;
    calls.TraverseStmt(const_cast<clang::Stmt *>(statement));return calls.found;
  });
}

bool HasDeclarationThreadSafetyContract(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  struct Contracts:clang::DynamicRecursiveASTVisitor {
    bool found=false;
    bool VisitNamedDecl(clang::NamedDecl *named) override {
      for(const auto *attribute:named->attrs())
        found|=!attribute->isImplicit() && IsPublishedThreadSafetyAttribute(attribute);
      return true;
    }
  } contracts;
  contracts.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  return contracts.found;
}

bool HasDeclarationNativeEmissionPolicy(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  auto Policy=[](const clang::NamedDecl *named) {
    if(!named)return false;
    if(const auto *function=llvm::dyn_cast<clang::FunctionDecl>(named)) {
      const auto convention=function->getType()->castAs<clang::FunctionType>()->getCallConv();
      if(convention==clang::CC_AArch64VectorCall || convention==clang::CC_AArch64SVEPCS)return true;
    }
    for(const auto *attribute:named->attrs())
      if(!attribute->isImplicit() && llvm::isa<clang::AArch64VectorPcsAttr,clang::AArch64SVEPcsAttr,clang::TargetAttr,clang::TargetVersionAttr,clang::TargetClonesAttr,clang::MinVectorWidthAttr,clang::SectionAttr,clang::UsedAttr,clang::RetainAttr,clang::WeakAttr,clang::NoSanitizeAttr,clang::DisableSanitizerInstrumentationAttr,clang::NoProfileFunctionAttr,clang::NoInstrumentFunctionAttr,clang::NoStackProtectorAttr,clang::NoDebugAttr>(attribute))return true;
    return false;
  };
  struct Declarations : clang::DynamicRecursiveASTVisitor {
    decltype(Policy) &policy;bool found=false;
    explicit Declarations(decltype(Policy) &policy):policy(policy) {}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
  } declarations(Policy);
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  if(declarations.found)return true;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Locals : clang::DynamicRecursiveASTVisitor {
      decltype(Policy) &policy;bool found=false;
      explicit Locals(decltype(Policy) &policy):policy(policy) {}
      bool VisitVarDecl(clang::VarDecl *variable) override{found|=policy(variable);return true;}
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override{found|=policy(expression->getCallOperator());return true;}
    } locals(Policy);
    locals.TraverseStmt(const_cast<clang::Stmt *>(statement));return locals.found;
  });
}

bool HasDeclarationNativeFunctionEffects(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  struct Effects:clang::DynamicRecursiveASTVisitor {
    bool found=false;
    bool VisitFunctionProtoType(clang::FunctionProtoType *type) override {
      found|=!type->getFunctionEffects().empty();return true;
    }
  };
  struct Declarations:clang::DynamicRecursiveASTVisitor {
    Effects effects;
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitNamedDecl(clang::NamedDecl *named) override {
      if(const auto *value=llvm::dyn_cast<clang::ValueDecl>(named))effects.TraverseType(value->getType());
      if(const auto *alias=llvm::dyn_cast<clang::TypedefNameDecl>(named))effects.TraverseType(alias->getUnderlyingType());
      if(const auto *method=llvm::dyn_cast<clang::ObjCMethodDecl>(named))effects.TraverseType(method->getObjC3FunctionType());
      return true;
    }
  } declarations;
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  if(declarations.effects.found)return true;
  auto Scan=[](const clang::Stmt *statement) {
    struct Values:clang::DynamicRecursiveASTVisitor {
      Effects effects;
      bool VisitExpr(clang::Expr *expression) override {
        if(!expression->getType().isNull())effects.TraverseType(expression->getType());return true;
      }
      bool VisitNamedDecl(clang::NamedDecl *named) override {
        if(const auto *value=llvm::dyn_cast<clang::ValueDecl>(named))effects.TraverseType(value->getType());return true;
      }
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override {
        effects.TraverseType(expression->getCallOperator()->getType());return true;
      }
    } values;
    values.TraverseStmt(const_cast<clang::Stmt *>(statement));return values.effects.found;
  };
  struct Constraints:clang::DynamicRecursiveASTVisitor {
    decltype(Scan) &scan;bool found=false;
    explicit Constraints(decltype(Scan) &scan):scan(scan){}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitFunctionDecl(clang::FunctionDecl *function) override {
      found|=scan(function->getTrailingRequiresClause().ConstraintExpr);return true;
    }
    bool VisitTemplateDecl(clang::TemplateDecl *pattern) override {
      found|=scan(pattern->getTemplateParameters()->getRequiresClause());return true;
    }
    bool VisitConceptDecl(clang::ConceptDecl *concept_decl) override {
      found|=scan(concept_decl->getConstraintExpr());return true;
    }
  } constraints(Scan);
  constraints.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  return constraints.found || HasPublishedExpression(declaration,Scan);
}

bool HasDeclarationNativeObjectExpressions(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  // Visit signature/type/constraint expressions as well as published bodies,
  // defaults and initializers. Hidden implementation statements create no claim.
  struct Implementations:clang::DynamicRecursiveASTVisitor {
    llvm::SmallPtrSet<const clang::Stmt *,32> skipped;
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitFunctionDecl(clang::FunctionDecl *function) override {
      if(!PublishesFunctionBody(function)) {
        if(function->doesThisDeclarationHaveABody())skipped.insert(function->getBody());
        if(const auto *constructor=llvm::dyn_cast<clang::CXXConstructorDecl>(function))
          for(const auto *initializer:constructor->inits())skipped.insert(initializer->getInit());
      }
      return true;
    }
    bool VisitObjCMethodDecl(clang::ObjCMethodDecl *method) override {
      if(method->hasBody())skipped.insert(method->getBody());return true;
    }
    bool VisitVarDecl(clang::VarDecl *variable) override {
      if(!llvm::isa<clang::ParmVarDecl>(variable) && variable->hasInit() && !PublishesVariableInitializer(variable))skipped.insert(variable->getInit());return true;
    }
  } implementations;
  implementations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  struct Expressions:clang::DynamicRecursiveASTVisitor {
    const decltype(implementations.skipped) &skipped;bool found=false;
    explicit Expressions(const decltype(implementations.skipped) &skipped):skipped(skipped){}
    bool TraverseStmt(clang::Stmt *statement) override {
      if(statement && skipped.contains(statement))return true;
      return clang::DynamicRecursiveASTVisitor::TraverseStmt(statement);
    }
    bool VisitExpr(clang::Expr *expression) override {
      found|=llvm::isa<clang::ObjCPropertyRefExpr,clang::ObjCSubscriptRefExpr,clang::ObjCSelectorExpr,clang::ObjCProtocolExpr,
          clang::ObjCEncodeExpr,clang::ObjCAvailabilityCheckExpr,clang::ObjCBoolLiteralExpr,clang::ObjCStringLiteral,clang::ObjCBoxedExpr,
          clang::ObjCArrayLiteral,clang::ObjCDictionaryLiteral,clang::ObjCIsaExpr,
          clang::ObjCIndirectCopyRestoreExpr,clang::ObjCBridgedCastExpr,clang::PseudoObjectExpr>(expression);
      if(const auto *opaque=llvm::dyn_cast<clang::OpaqueValueExpr>(expression))found|=opaque->isUnique();
      return true;
    }
  } expressions(implementations.skipped);
  expressions.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));return expressions.found;
}

bool HasDeclarationNativeLifetime(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  auto Policy=[](const clang::NamedDecl *named) {
    if(!named)return false;
    if(const auto *function=llvm::dyn_cast<clang::FunctionDecl>(named))
      if(!NativeReceiverLifetimeCaptures(function).empty())return true;
    for(const auto *attribute:named->attrs())
      if(!attribute->isImplicit() && IsPublishedNativeLifetimeAttribute(attribute)) {
        return true;
      }
    return false;
  };
  struct Declarations : clang::DynamicRecursiveASTVisitor {
    decltype(Policy) &policy;bool found=false;
    explicit Declarations(decltype(Policy) &policy):policy(policy) {}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
  } declarations(Policy);
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  if(declarations.found)return true;
  auto Scan=[&](const clang::Stmt *statement) {
    struct Locals : clang::DynamicRecursiveASTVisitor {
      decltype(Policy) &policy;bool found=false;
      explicit Locals(decltype(Policy) &policy):policy(policy) {}
      bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override{found|=policy(expression->getCallOperator());return true;}
    } locals(Policy);
    locals.TraverseStmt(const_cast<clang::Stmt *>(statement));return locals.found;
  };
  struct Constraints:clang::DynamicRecursiveASTVisitor {
    decltype(Scan) &scan;bool found=false;
    explicit Constraints(decltype(Scan) &scan):scan(scan){}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitFunctionDecl(clang::FunctionDecl *function) override {
      found|=scan(function->getTrailingRequiresClause().ConstraintExpr);return true;
    }
    bool VisitTemplateDecl(clang::TemplateDecl *pattern) override {
      found|=scan(pattern->getTemplateParameters()->getRequiresClause());return true;
    }
    bool VisitConceptDecl(clang::ConceptDecl *concept_decl) override {
      found|=scan(concept_decl->getConstraintExpr());return true;
    }
  } constraints(Scan);
  constraints.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  return constraints.found || HasPublishedExpression(declaration,Scan);
}

bool IsPublishedOutOfLineMethodDefinition(const clang::NamedDecl *declaration) {
  const auto *method=llvm::dyn_cast_or_null<clang::CXXMethodDecl>(declaration);
  return method && method->isOutOfLine() && method->doesThisDeclarationHaveABody() &&
      !method->isTemplated() && !method->getParent()->isDependentContext() &&
      PublishesFunctionBody(method);
}
bool HasDeclarationOutOfLineMethodDefinitions(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  struct Methods:clang::DynamicRecursiveASTVisitor {
    bool found=false;
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitCXXMethodDecl(clang::CXXMethodDecl *method) override {
      found|=IsPublishedOutOfLineMethodDefinition(method->getDefinition());return true;
    }
  } methods;
  methods.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));return methods.found;
}

std::vector<const clang::FunctionDecl *> PublishedConditionalExplicitFunctions(const clang::NamedDecl *declaration) {
  std::vector<const clang::FunctionDecl *> functions;
  if(llvm::isa<clang::NamespaceDecl>(declaration))return functions;
  llvm::SmallPtrSet<const clang::FunctionDecl *,32> seen;
  struct Predicates:clang::DynamicRecursiveASTVisitor {
    std::vector<const clang::FunctionDecl *> &functions;
    llvm::SmallPtrSetImpl<const clang::FunctionDecl *> &seen;
    bool bodies;
    Predicates(decltype(functions) f,decltype(seen) s,bool b):functions(f),seen(s),bodies(b){}
    bool TraverseStmt(clang::Stmt *statement) override {
      return !bodies || clang::DynamicRecursiveASTVisitor::TraverseStmt(statement);
    }
    bool VisitFunctionDecl(clang::FunctionDecl *function) override {
      if(!function->isImplicit() && clang::ExplicitSpecifier::getFromDecl(function).getExpr() &&
          seen.insert(function->getCanonicalDecl()).second)functions.push_back(function);
      return true;
    }
  } declarations(functions,seen,false);
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    Predicates values(functions,seen,true);values.TraverseStmt(const_cast<clang::Stmt *>(statement));return false;
  });
  return functions;
}

bool HasDeclarationNativeObjectPolicy(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  auto Policy=[](const clang::NamedDecl *named) {
    if(!named)return false;
    for(const auto *attribute:named->attrs())
      if(!attribute->isImplicit() && IsPublishedNativeObjectPolicy(attribute)) {
        return true;
      }
    return false;
  };
  struct Declarations : clang::DynamicRecursiveASTVisitor {
    decltype(Policy) &policy;bool found=false;
    explicit Declarations(decltype(Policy) &policy):policy(policy) {}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
  } declarations(Policy);
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  if(declarations.found)return true;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Locals : clang::DynamicRecursiveASTVisitor {
      decltype(Policy) &policy;bool found=false;
      explicit Locals(decltype(Policy) &policy):policy(policy) {}
      bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override{found|=policy(expression->getCallOperator());return true;}
    } locals(Policy);
    locals.TraverseStmt(const_cast<clang::Stmt *>(statement));return locals.found;
  });
}

bool HasDeclarationNativeFunctionPolicy(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  auto Policy=[](const clang::NamedDecl *named) {
    if(!named)return false;
    for(const auto *attribute:named->attrs())
      if(!attribute->isImplicit() && IsPublishedNativeFunctionPolicy(attribute)) {
        if(llvm::isa<clang::NoBuiltinAttr>(attribute))
          if(const auto *function=llvm::dyn_cast<clang::FunctionDecl>(named);
              function && !PublishesFunctionBody(function))continue;
        return true;
      }
    return false;
  };
  struct Declarations : clang::DynamicRecursiveASTVisitor {
    decltype(Policy) &policy;bool found=false;
    explicit Declarations(decltype(Policy) &policy):policy(policy) {}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
  } declarations(Policy);
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  if(declarations.found)return true;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Locals : clang::DynamicRecursiveASTVisitor {
      decltype(Policy) &policy;bool found=false;
      explicit Locals(decltype(Policy) &policy):policy(policy) {}
      bool VisitNamedDecl(clang::NamedDecl *named) override{found|=policy(named);return true;}
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override{found|=policy(expression->getCallOperator());return true;}
    } locals(Policy);
    locals.TraverseStmt(const_cast<clang::Stmt *>(statement));return locals.found;
  });
}

bool HasDeclarationNativeCleanup(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Cleanup : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitVarDecl(clang::VarDecl *variable) override {
        found|=variable->hasAttr<clang::CleanupAttr>() || variable->hasAttr<clang::ObjCCleanupAttr>();return true;
      }
    } cleanup;
    cleanup.TraverseStmt(const_cast<clang::Stmt *>(statement));return cleanup.found;
  });
}

bool HasDeclarationNativeStorageLifetime(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return false;
  auto Storage=[](const clang::NamedDecl *named) {
    if(!named)return false;
    for(const auto *attribute:named->attrs())
      if(!attribute->isImplicit() && llvm::isa<clang::ConstructorAttr,clang::DestructorAttr,clang::InitPriorityAttr,clang::ConstInitAttr,clang::NoDestroyAttr,clang::AlwaysDestroyAttr,clang::CleanupAttr,clang::ObjCCleanupAttr,clang::ObjCResourceAttr>(attribute))return true;
    return false;
  };
  struct Declarations : clang::DynamicRecursiveASTVisitor {
    decltype(Storage) &storage;bool found=false;
    explicit Declarations(decltype(Storage) &storage):storage(storage) {}
    bool TraverseStmt(clang::Stmt *) override{return true;}
    bool VisitNamedDecl(clang::NamedDecl *named) override{found|=storage(named);return true;}
  } declarations(Storage);
  declarations.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
  if(declarations.found)return true;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Locals : clang::DynamicRecursiveASTVisitor {
      decltype(Storage) &storage;bool found=false;
      explicit Locals(decltype(Storage) &storage):storage(storage) {}
      bool VisitVarDecl(clang::VarDecl *variable) override{found|=storage(variable);return true;}
    } locals(Storage);
    locals.TraverseStmt(const_cast<clang::Stmt *>(statement));return locals.found;
  });
}

bool HasDeclarationAtomicManagedProperty(const clang::NamedDecl *declaration) {
  const auto &context=declaration->getASTContext();
  if(!context.getLangOpts().ObjC3 || !context.getLangOpts().ObjCAutoRefCount)return false;
  auto Atomic=[&context](const clang::ObjCPropertyDecl *property) {
    return property && property->isAtomic() &&
        (clang::containsObjC3CarrierManagedStorage(property->getType()) ||
         (property->getType()->isRecordType() && clang::getObjC3ValueTypeFacts(context,
             property->getType(),clang::ObjC3PayloadPosition::OptionalElement).HasARCManagedRecordFields));
  };
  if(Atomic(llvm::dyn_cast<clang::ObjCPropertyDecl>(declaration)))return true;
  if(const auto *container=llvm::dyn_cast<clang::ObjCContainerDecl>(declaration))
    for(const auto *property:container->properties())if(Atomic(property))return true;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Accesses : clang::DynamicRecursiveASTVisitor {
      const clang::ASTContext &context;bool found=false;
      explicit Accesses(const clang::ASTContext &context):context(context) {}
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        if(const auto *method=message->getMethodDecl())
          if(const auto *property=method->findPropertyDecl())
            found|=property->isAtomic() && (clang::containsObjC3CarrierManagedStorage(property->getType()) ||
                (property->getType()->isRecordType() && clang::getObjC3ValueTypeFacts(context,
                    property->getType(),clang::ObjC3PayloadPosition::OptionalElement).HasARCManagedRecordFields));
        return true;
      }
    } visitor(context);
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeLambdaArgumentABI(const clang::NamedDecl *declaration) {
  if(!declaration->getASTContext().getLangOpts().CPlusPlus)return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Closures : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitLambdaExpr(clang::LambdaExpr *closure) override {
        found|=!closure->getLambdaClass()->canPassInRegisters();return true;
      }
    } closures;
    closures.TraverseStmt(const_cast<clang::Stmt *>(statement));return closures.found;
  });
}

bool HasDeclarationNativeMRCRecordPayload(const clang::NamedDecl *declaration) {
  const auto &context=declaration->getASTContext();
  if(const auto *value=llvm::dyn_cast<clang::ValueDecl>(declaration))
    if(RequiresNativeMRCRecordPayload(value->getType(),context))return true;
  if(const auto *alias=llvm::dyn_cast<clang::TypedefNameDecl>(declaration))
    if(RequiresNativeMRCRecordPayload(alias->getUnderlyingType(),context))return true;
  if(const auto *method=llvm::dyn_cast<clang::ObjCMethodDecl>(declaration)) {
    if(RequiresNativeMRCRecordPayload(method->getReturnType(),context))return true;
    for(const auto *parameter:method->parameters())
      if(RequiresNativeMRCRecordPayload(parameter->getType(),context))return true;
  }
  return HasPublishedExpression(declaration,[declaration](const clang::Stmt *statement) {
    struct Values : clang::DynamicRecursiveASTVisitor {
      const clang::ASTContext &context;bool found=false;
      explicit Values(const clang::ASTContext &context):context(context) {}
      bool VisitExpr(clang::Expr *expression) override {
        found|=RequiresNativeMRCRecordPayload(expression->getType(),context);return true;
      }
      bool VisitVarDecl(clang::VarDecl *variable) override {
        found|=RequiresNativeMRCRecordPayload(variable->getType(),context);return true;
      }
    } visitor(declaration->getASTContext());
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeARCRecordPayload(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[declaration](const clang::Stmt *statement) {
    struct Values : clang::DynamicRecursiveASTVisitor {
      const clang::ASTContext &context;bool found=false;
      explicit Values(const clang::ASTContext &context):context(context) {}
      bool VisitExpr(clang::Expr *expression) override {
        found|=RequiresNativeARCRecordPayload(expression->getType(),context);return true;
      }
      bool VisitVarDecl(clang::VarDecl *variable) override {
        found|=RequiresNativeARCRecordPayload(variable->getType(),context);return true;
      }
    } visitor(declaration->getASTContext());
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeCarrierLambda(const clang::NamedDecl *declaration) {
  if(!declaration->getASTContext().getLangOpts().ObjC3 ||
     !declaration->getASTContext().getLangOpts().CPlusPlus)return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Captures : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitLambdaExpr(clang::LambdaExpr *lambda) override {
        for(const auto *field:lambda->getLambdaClass()->fields()) {
          auto type=field->getType();
          if(!type->isReferenceType() && (type->isDependentType() ||
             clang::containsObjC3CarrierCppStorage(type)))found=true;
        }
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeByrefStorage(const clang::NamedDecl *declaration) {
  const auto &context=declaration->getASTContext();const auto &triple=context.getTargetInfo().getTriple();
  if(!context.getLangOpts().ObjC3 || (triple.getArch()!=llvm::Triple::x86_64 && triple.getArch()!=llvm::Triple::aarch64) ||
      !triple.isOSLinux() || !triple.isGNUEnvironment() ||
      context.getLangOpts().ObjCRuntime.getAsString()!="gnustep-2.2")return false;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Byref : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitBlockExpr(clang::BlockExpr *block) override {
        for(const auto &capture:block->getBlockDecl()->captures())found|=capture.isByRef();
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeBlockAlignment(const clang::NamedDecl *declaration) {
  auto &context=declaration->getASTContext();const auto &triple=context.getTargetInfo().getTriple();
  if(!context.getLangOpts().ObjC3 || (triple.getArch()!=llvm::Triple::x86_64 && triple.getArch()!=llvm::Triple::aarch64) ||
      !triple.isOSLinux() || !triple.isGNUEnvironment() ||
      context.getLangOpts().ObjCRuntime.getAsString()!="gnustep-2.2")return false;
  return HasPublishedExpression(declaration,[&](const clang::Stmt *statement) {
    struct Alignment : clang::DynamicRecursiveASTVisitor {
      clang::ASTContext &context;bool found=false;
      explicit Alignment(clang::ASTContext &context):context(context) {}
      bool VisitVarDecl(clang::VarDecl *variable) override {
        // Publication of local alignment is part of this contract even if a
        // particular instantiation does not need an aligned heap Block.
        if(variable->isLocalVarDecl())
          for(const auto *attribute:variable->attrs())
            if(!attribute->isImplicit() && llvm::isa<clang::AlignedAttr>(attribute))found=true;
        return true;
      }
      bool VisitBlockExpr(clang::BlockExpr *block) override {
        for(const auto &capture:block->getBlockDecl()->captures()) {
          if(capture.isByRef())continue;
          auto type=capture.getCaptureType();
          if(type->isDependentType()){found=true;continue;}
          if(!type->isIncompleteType() &&
              (context.getTypeAlignInChars(type)>clang::CharUnits::fromQuantity(16) ||
               context.getDeclAlign(capture.getVariable())>clang::CharUnits::fromQuantity(16)))found=true;
        }
        return true;
      }
    } visitor(context);
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationMixedCarrierCall(const clang::NamedDecl *declaration) {
  if(const auto *method=llvm::dyn_cast<clang::ObjCMethodDecl>(declaration))
    if(HasNativeMixedCarrierCallType(method->getObjC3FunctionType()))return true;
  if(const auto *container=llvm::dyn_cast<clang::ObjCContainerDecl>(declaration))
    for(const auto *method:container->methods())
      if(HasNativeMixedCarrierCallType(method->getObjC3FunctionType()))return true;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Calls : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCallExpr(clang::CallExpr *call) override {
        found|=HasNativeMixedCarrierCallType(call->getCallee()->getType());return true;
      }
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        if(const auto *method=message->getMethodDecl())found|=HasNativeMixedCarrierCallType(method->getObjC3FunctionType());return true;
      }
      bool VisitBlockExpr(clang::BlockExpr *block) override {
        found|=HasNativeMixedCarrierCallType(block->getType());return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCppCarrierRuntime(const clang::NamedDecl *declaration) {
  if(const auto *method=llvm::dyn_cast<clang::ObjCMethodDecl>(declaration))
    if(HasNativeCppCarrierCallType(method->getObjC3FunctionType()))return true;
  if(const auto *container=llvm::dyn_cast<clang::ObjCContainerDecl>(declaration))
    for(const auto *method:container->methods())
      if(HasNativeCppCarrierCallType(method->getObjC3FunctionType()) ||
          HasNativeCppCarrierRuntimeType(method->getObjC3FunctionType()))return true;
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Calls : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCallExpr(clang::CallExpr *call) override {found|=HasNativeCppCarrierRuntimeType(call->getCallee()->getType());return true;}
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        if(const auto *method=message->getMethodDecl())found|=HasNativeCppCarrierCallType(method->getObjC3FunctionType());return true;
      }
      bool VisitBlockExpr(clang::BlockExpr *block) override {
        found|=HasNativeCppCarrierRuntimeType(block->getType());
        for(const auto &capture:block->getBlockDecl()->captures())found|=IsNativeCppCarrierValue(capture.getCaptureType());
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCheckedCppRecordResult(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Results : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCallExpr(clang::CallExpr *call) override {
        found|=HasNativeCheckedCppRecordResultType(call->getCallee()->getType());
        if(const auto *function=call->getDirectCallee())found|=HasNativeCheckedCppRecordResultType(function->getType());
        return true;
      }
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        if(const auto *method=message->getMethodDecl())found|=HasNativeCheckedCppRecordResultType(method->getObjC3FunctionType());
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCppCarrierStorage(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Storage : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitExpr(clang::Expr *expression) override {
        if(llvm::isa<clang::ImplicitValueInitExpr,clang::CXXScalarValueInitExpr>(expression) ||
            (llvm::isa<clang::InitListExpr>(expression) && llvm::cast<clang::InitListExpr>(expression)->getNumInits()==0)) {
          auto type=clang::QualType(expression->getType()->getBaseElementTypeUnsafe(),0).getCanonicalType();
          found|=llvm::isa<clang::ObjC3OptionalType>(type.getTypePtr()) &&
              clang::hasObjC3CarrierCppPayload(type) && !clang::hasObjC3CarrierManagedPayload(type);
        }
        return true;
      }
      bool VisitCXXNewExpr(clang::CXXNewExpr *allocation) override {
        auto type=clang::QualType(allocation->getAllocatedType()->getBaseElementTypeUnsafe(),0);
        found|=IsNativeCppCarrierValue(type);return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCheckedCppMessage(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Messages : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        const auto *method=message->getMethodDecl();
        const auto *record=message->getType()->getAsCXXRecordDecl();
        found|=method && method->getObjC3FunctionEffects().Throws!=clang::ObjC3ThrowsKind::None &&
            record && record->hasNonTrivialDestructor();
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCppCarrierComposition(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[declaration](const clang::Stmt *statement) {
    struct Values : clang::DynamicRecursiveASTVisitor {
      const clang::ASTContext &context;bool found=false;
      explicit Values(const clang::ASTContext &context):context(context) {}
      bool VisitExpr(clang::Expr *expression) override {
        found|=RequiresNativeCppCarrierComposition(expression->getType(),context);return true;
      }
      bool VisitVarDecl(clang::VarDecl *variable) override {
        found|=RequiresNativeCppCarrierComposition(variable->getType(),context);return true;
      }
      bool VisitCXXNewExpr(clang::CXXNewExpr *allocation) override {
        found|=RequiresNativeCppCarrierComposition(allocation->getAllocatedType(),context) ||
            (allocation->isArray() && clang::containsObjC3CarrierCppStorage(allocation->getAllocatedType()));
        return true;
      }
      bool VisitCXXDeleteExpr(clang::CXXDeleteExpr *disposal) override {
        auto type=disposal->getDestroyedType();
        found|=!type.isNull() && (RequiresNativeCppCarrierComposition(type,context) ||
            (disposal->isArrayForm() && clang::containsObjC3CarrierCppStorage(type)));return true;
      }
    } visitor(declaration->getASTContext());
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCppCarrierCall(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Calls : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCXXNewExpr(clang::CXXNewExpr *allocation) override {
        const auto type=allocation->getAllocatedType();
        found|=!type.isNull() && IsNativeCppCarrierValue(clang::QualType(type->getBaseElementTypeUnsafe(),0));return true;
      }
      bool VisitCXXDeleteExpr(clang::CXXDeleteExpr *disposal) override {
        const auto type=disposal->getDestroyedType();
        found|=!type.isNull() && IsNativeCppCarrierValue(clang::QualType(type->getBaseElementTypeUnsafe(),0));return true;
      }
      bool VisitCXXPseudoDestructorExpr(clang::CXXPseudoDestructorExpr *destructor) override {
        found|=IsNativeCppCarrierValue(destructor->getDestroyedType());return true;
      }
      bool VisitCallExpr(clang::CallExpr *call) override {
        found|=HasNativeCppCarrierCallType(call->getCallee()->getType());
        if(const auto *function=call->getDirectCallee())found|=HasNativeCppCarrierCallType(function->getType());
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationResourceKeyPathValue(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[declaration](const clang::Stmt *statement) {
    struct Literals : clang::DynamicRecursiveASTVisitor {
      const clang::ASTContext &context;bool found=false;
      explicit Literals(const clang::ASTContext &context):context(context) {}
      bool VisitCompoundLiteralExpr(clang::CompoundLiteralExpr *literal) override {
        if(!clang::getObjC3KeyPathLiteralDescriptor(literal))return true;
        clang::ObjC3KeyPathInfo info;
        if(clang::getObjC3KeyPathInfo(literal->getType(),info))
          found|=ContainsNativeKeyPathResourceValue(info.Value,context);
        // A scalar final value can traverse a resource-owning record. Its
        // generated accessor, rather than only its signature, owns that value.
        struct Accessors : clang::DynamicRecursiveASTVisitor {
          const clang::ASTContext &context;bool &found;
          Accessors(const clang::ASTContext &context,bool &found):context(context),found(found) {}
          bool VisitDeclRefExpr(clang::DeclRefExpr *reference) override {
            const auto *function=llvm::dyn_cast<clang::FunctionDecl>(reference->getDecl());
            if(!function || !function->isImplicit() || !function->getIdentifier() || !function->getName().starts_with("__objc3_keypath_") || !function->hasBody())return true;
            struct Values : clang::DynamicRecursiveASTVisitor {
              const clang::ASTContext &context;bool &found;
              Values(const clang::ASTContext &context,bool &found):context(context),found(found) {}
              bool VisitExpr(clang::Expr *expression) override {
                found|=ContainsNativeKeyPathResourceValue(expression->getType(),context);return true;
              }
              bool VisitVarDecl(clang::VarDecl *variable) override {
                found|=ContainsNativeKeyPathResourceValue(variable->getType(),context);return true;
              }
            } values(context,found);
            values.TraverseStmt(const_cast<clang::Stmt *>(function->getBody()));return true;
          }
        } accessors(context,found);
        accessors.TraverseStmt(literal->getInitializer());return true;
      }
    } visitor(declaration->getASTContext());
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationCheckedKeyPathAccess(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Literals : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitCompoundLiteralExpr(clang::CompoundLiteralExpr *literal) override {
        clang::ObjC3KeyPathInfo info;
        if (!clang::getObjC3KeyPathLiteralDescriptor(literal) ||
            !clang::getObjC3KeyPathInfo(literal->getType(), info))
          return true;
        for (const auto *accessor : {info.Get, info.Set}) {
          if (!accessor)
            continue;
          const auto *prototype = accessor->getType()->getPointeeType()
                                      ->getAs<clang::FunctionProtoType>();
          found |= prototype &&
              prototype->getObjC3FunctionEffects().Throws != clang::ObjC3ThrowsKind::None;
        }
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

bool HasDeclarationCheckedKeyPathSubscript(const clang::NamedDecl *declaration,
                                           bool require_update) {
  return HasPublishedExpression(declaration, [require_update](const clang::Stmt *statement) {
    struct Subscripts : clang::DynamicRecursiveASTVisitor {
      explicit Subscripts(bool require_update) : require_update(require_update) {}
      bool require_update;
      bool found = false;
      bool VisitPseudoObjectExpr(clang::PseudoObjectExpr *expression) override {
        const auto *checked = clang::getObjC3CheckedKeyPathSyntax(expression);
        if (!checked || !clang::getObjC3KeyPathSubscript(checked->getOperand()))
          return true;
        const auto *written = checked->getOperand()->IgnoreParenImpCasts();
        const auto *assignment = llvm::dyn_cast<clang::CompoundAssignOperator>(written);
        const auto *increment = llvm::dyn_cast<clang::UnaryOperator>(written);
        found |= !require_update || assignment ||
                 (increment && increment->isIncrementDecrementOp());
        return true;
      }
    } visitor(require_update);
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

bool HasDeclarationNullableKeyPathWrite(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Literals : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCompoundLiteralExpr(clang::CompoundLiteralExpr *literal) override {
        found |= clang::hasObjC3NullableKeyPathWrite(literal);return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNSObjectStorage(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [declaration](const clang::Stmt *statement) {
    struct Storage : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      void NoteType(clang::QualType type) {
        if (type.isNull() || found) return;
        std::string contracts;
        AppendNativeTypeContracts(contracts,type,*context,"body");
        found |= contracts.find(";nsobject-storage:v1;")!=std::string::npos;
      }
      const clang::ASTContext *context=nullptr;
      bool VisitType(clang::Type *type) override {NoteType(clang::QualType(type,0));return true;}
      bool VisitVarDecl(clang::VarDecl *variable) override {NoteType(variable->getType());return true;}
      bool VisitDeclRefExpr(clang::DeclRefExpr *reference) override {NoteType(reference->getDecl()->getType());return true;}
      bool VisitCallExpr(clang::CallExpr *call) override {
        if(const auto *function=call->getDirectCallee()) {NoteType(function->getType());}
        return true;
      }
    } visitor;
    visitor.context=&declaration->getASTContext();
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationAutomaticOwnerUnwind(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Owners : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitObjCAtCatchStmt(clang::ObjCAtCatchStmt *) override {found = true;return true;}
      bool VisitCXXCatchStmt(clang::CXXCatchStmt *) override {found = true;return true;}
      bool VisitBinaryOperator(clang::BinaryOperator *operation) override {
        if (operation->getOpcode()==clang::BO_Assign) {
          auto type=operation->getLHS()->getType();
          found |= type->isBlockPointerType() || type->isDependentType();
        }
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeArrayLifetime(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Owners : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitVarDecl(clang::VarDecl *variable) override {
        const auto &context=variable->getASTContext();
        found |= variable->hasLocalStorage() && context.getAsConstantArrayType(variable->getType()) &&
                 context.getBaseElementType(variable->getType())->getAsCXXRecordDecl();
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeSubobject(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement, const clang::NamedDecl *owner) {
    if (llvm::isa<clang::CXXConstructorDecl, clang::CXXDestructorDecl>(owner))
      if (const auto *function=llvm::dyn_cast<clang::FunctionDecl>(owner);
          function && PublishesFunctionBody(function) && function->getDefinition() && function->getDefinition()->getBody()) return true;
    struct Subobjects : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCXXConstructorDecl(clang::CXXConstructorDecl *method) override {found |= !method->isImplicit() && method->hasBody();return true;}
      bool VisitCXXDestructorDecl(clang::CXXDestructorDecl *method) override {found |= !method->isImplicit() && method->hasBody();return true;}
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeAllocation(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Allocation : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitCXXNewExpr(clang::CXXNewExpr *) override {found = true;return true;}
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeDisposal(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Disposal : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitCXXDeleteExpr(clang::CXXDeleteExpr *) override {found = true;return true;}
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationInitializedOwner(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Owners : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitVarDecl(clang::VarDecl *variable) override {
        const auto type=variable->getType();
        found |= variable->hasInit() && (type->isRecordType() || type->isArrayType()) &&
                 type.isDestructedType()!=clang::QualType::DK_none;
        return true;
      }
      bool VisitLambdaExpr(clang::LambdaExpr *lambda) override {
        found |= !lambda->getLambdaClass()->hasTrivialDestructor();return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationNativeFinally(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Finally : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitObjCAtFinallyStmt(clang::ObjCAtFinallyStmt *) override {found = true;return true;}
      bool VisitObjCAtThrowStmt(clang::ObjCAtThrowStmt *statement) override {found |= !statement->getThrowExpr();return true;}
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationManagedRuntimeScope(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Scopes : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitObjCAutoreleasePoolStmt(clang::ObjCAutoreleasePoolStmt *) override {found = true;return true;}
      bool VisitObjCAtSynchronizedStmt(clang::ObjCAtSynchronizedStmt *) override {found = true;return true;}
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationBorrowedReceiverResult(const clang::NamedDecl *declaration) {
  if(declaration->hasAttr<clang::ObjCReturnsInnerPointerAttr>())return true;
  if(const auto *container=llvm::dyn_cast<clang::ObjCContainerDecl>(declaration))
    for(const auto *method:container->methods())
      if(method->hasAttr<clang::ObjCReturnsInnerPointerAttr>())return true;
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Receivers : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        const auto *method=message->getMethodDecl();
        found |= method && method->hasAttr<clang::ObjCReturnsInnerPointerAttr>();return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationBorrowedInteriorStorage(const clang::NamedDecl *declaration) {
  // Published inline/template/default expressions must be checked under the
  // same interior-storage ownership rules as the producer. Conservatively
  // require admission for every published ivar expression, including scalar
  // ones, rather than duplicating Sema's address-use classification here.
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Storage : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitObjCIvarRefExpr(clang::ObjCIvarRefExpr *) override {found = true; return true;}
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

PublishedBorrowedCallableContracts ReadPublishedBorrowedCallableContracts(const clang::NamedDecl *declaration) {
  PublishedBorrowedCallableContracts contracts;
  HasPublishedExpression(declaration, [&](const clang::Stmt *statement) {
    struct Ownership : clang::DynamicRecursiveASTVisitor {
      PublishedBorrowedCallableContracts &contracts;
      explicit Ownership(PublishedBorrowedCallableContracts &contracts) : contracts(contracts) {}
      void NoteType(clang::QualType type) {
        for (unsigned depth = 0; !type.isNull() && depth != 64; ++depth) {
          if (const auto *function = type->getAs<clang::FunctionType>()) {
            contracts.result |= function->hasObjC3BorrowedResult();
            if (const auto *prototype = llvm::dyn_cast<clang::FunctionProtoType>(function);
                prototype && prototype->hasExtParameterInfos())
              contracts.parameters |= llvm::any_of(prototype->getExtParameterInfos(), [](const auto info) {
                return IsCanonicalBorrowedParameter(info);
              });
            return;
          }
          if (type->isPointerType() || type->isBlockPointerType() || type->isReferenceType())
            type = type->getPointeeType();
          else if (const auto *member = type->getAs<clang::MemberPointerType>()) type = member->getPointeeType();
          else return;
        }
      }
      bool VisitType(clang::Type *type) override {NoteType(clang::QualType(type, 0)); return true;}
      bool VisitDeclRefExpr(clang::DeclRefExpr *reference) override {NoteType(reference->getDecl()->getType()); return true;}
      bool VisitMemberExpr(clang::MemberExpr *member) override {NoteType(member->getMemberDecl()->getType()); return true;}
      bool VisitCallExpr(clang::CallExpr *call) override {
        NoteType(call->getCallee()->getType());
        if (const auto *function = call->getDirectCallee()) NoteType(function->getType());
        return true;
      }
    } visitor(contracts);
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return contracts.result && contracts.parameters;
  });
  return contracts;
}

bool HasDeclarationNativeDependentAwait(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Awaits : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitDependentCoawaitExpr(clang::DependentCoawaitExpr *expression) override {
        found |= expression->isObjC3Await();return true;
      }
      bool VisitCoawaitExpr(clang::CoawaitExpr *expression) override {
        found |= expression->isTypeDependent() &&
                 llvm::isa_and_nonnull<clang::OpaqueValueExpr>(expression->getReadyExpr()) &&
                 llvm::isa_and_nonnull<clang::OpaqueValueExpr>(expression->getSuspendExpr()) &&
                 llvm::isa_and_nonnull<clang::OpaqueValueExpr>(expression->getResumeExpr()) &&
                 clang::getObjC3AwaitSourceExpression(expression);
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

bool HasDeclarationAsyncConsumedOwnership(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Ownership : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitType(clang::Type *type) override {
        if (const auto *function = llvm::dyn_cast<clang::FunctionProtoType>(type);
            function && function->getObjC3FunctionEffects().Async) {
          found |= function->getExtInfo().getProducesResult();
          for (unsigned i = 0; i != function->getNumParams(); ++i)
            found |= function->isParamConsumed(i) ||
                     function->getExtParameterInfo(i).isCFConsumed();
        }
        return true;
      }
      bool VisitFunctionDecl(clang::FunctionDecl *function) override {
        found |= HasNativeAsyncConsumedCallable(function); return true;
      }
      bool VisitCallExpr(clang::CallExpr *call) override {
        found |= HasNativeAsyncConsumedCallable(call->getDirectCallee()); return true;
      }
      bool VisitObjCMessageExpr(clang::ObjCMessageExpr *message) override {
        found |= HasNativeAsyncConsumedCallable(message->getMethodDecl()); return true;
      }
      bool VisitBlockDecl(clang::BlockDecl *block) override {
        found |= HasNativeAsyncConsumedCallable(block); return true;
      }
      void NoteSource(const clang::Expr *source) {
        if (!source) return;
        source = source->IgnoreImplicit()->IgnoreParenImpCasts();
        if (const auto *call = llvm::dyn_cast<clang::CallExpr>(source))
          found |= HasNativeConsumedCallable(call->getDirectCallee()) ||
                   clang::hasObjC3CFResultOwnership(call->getDirectCallee());
        if (const auto *message = llvm::dyn_cast<clang::ObjCMessageExpr>(source))
          found |= HasNativeConsumedCallable(message->getMethodDecl()) ||
                   clang::hasObjC3CFResultOwnership(message->getMethodDecl());
      }
      bool VisitCoawaitExpr(clang::CoawaitExpr *await) override {
        NoteSource(clang::getObjC3AwaitSourceExpression(await));
        return true;
      }
      bool VisitPseudoObjectExpr(clang::PseudoObjectExpr *expression) override {
        NoteSource(clang::getObjC3IsolationSourceSyntax(expression));
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

bool HasDeclarationDependentKeyPathTypeBody(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Types : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitType(clang::Type *type) override {
        found |= llvm::isa<clang::ObjC3DependentKeyPathType>(type);
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

bool HasDeclarationDependentKeyPathLiteral(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    struct Literals : clang::DynamicRecursiveASTVisitor {
      bool found = false;
      bool VisitCallExpr(clang::CallExpr *call) override {
        clang::ObjC3DependentKeyPathLiteralInfo literal;
        found |= clang::getObjC3DependentKeyPathLiteral(call, literal);
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return visitor.found;
  });
}

bool HasDeclarationCheckedKeyPathRead(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Literals : clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitCompoundLiteralExpr(clang::CompoundLiteralExpr *literal) override {
        found |= clang::hasObjC3CheckedKeyPathRead(literal);return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationLambda(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, ContainsLambda);
}
// A direct deduced result belongs to its complete published factory body.
// References/pointers and types originating in other factories remain separate.
bool IsPublishedDeducedFactory(const clang::FunctionDecl *function) {
  if(!function || !function->getDefinition() || !function->getDeclaredReturnType()->getContainedAutoType())return false;
  if(PublishesFunctionBody(function))return true;
  const auto *primary=function->getPrimaryTemplate();
  return primary && function->getTemplateSpecializationKind()!=clang::TSK_ExplicitSpecialization &&
         PublishesFunctionBody(primary->getTemplatedDecl());
}

std::vector<const clang::TagDecl *> PublishedFactoryResults(const clang::FunctionDecl *function) {
  if(!IsPublishedDeducedFactory(function))return {};
  struct Results:clang::DynamicRecursiveASTVisitor {
    const clang::FunctionDecl *function;
    std::vector<const clang::TagDecl *> tags;
    explicit Results(const clang::FunctionDecl *function):function(function) {}
    bool TraverseType(clang::QualType type,bool traverse_qualifier=true) override {
      return type.isNull() || clang::DynamicRecursiveASTVisitor::TraverseType(type.getCanonicalType(),traverse_qualifier);
    }
    bool TraverseTemplateArgument(const clang::TemplateArgument &argument) override {
      if(argument.getKind()==clang::TemplateArgument::Integral)return TraverseType(argument.getIntegralType());
      if(argument.getKind()==clang::TemplateArgument::NullPtr)return TraverseType(argument.getNullPtrType());
      if(argument.getKind()==clang::TemplateArgument::StructuralValue)return TraverseType(argument.getStructuralValueType());
      if(argument.getKind()==clang::TemplateArgument::Declaration) {
        if(const auto *object=llvm::dyn_cast<clang::TemplateParamObjectDecl>(argument.getAsDecl()))return TraverseType(object->getType());
        return TraverseType(argument.getParamTypeForDecl());
      }
      return clang::DynamicRecursiveASTVisitor::TraverseTemplateArgument(argument);
    }
    bool VisitTagType(clang::TagType *type) override {
      const auto *tag=type->getDecl();
      if(tag->getDefinition() && IsExpressionLocalTag(tag))
        for(const auto *scope=tag->getDeclContext();scope;scope=scope->getParent())
          if(const auto *owner=llvm::dyn_cast<clang::FunctionDecl>(scope)) {
            if(owner->getCanonicalDecl()==function->getCanonicalDecl() &&
                std::none_of(tags.begin(),tags.end(),[&](const auto *prior){return prior->getCanonicalDecl()==tag->getCanonicalDecl();}))tags.push_back(tag);
            break;
          }
      if(const auto *specialization=llvm::dyn_cast<clang::ClassTemplateSpecializationDecl>(tag))
        for(const auto &argument:specialization->getTemplateArgs().asArray())TraverseTemplateArgument(argument);
      return true;
    }
  } visitor(function);
  visitor.TraverseType(function->getReturnType());return visitor.tags;
}

const clang::TagDecl *PublishedFactoryResult(const clang::FunctionDecl *function) {
  const auto results=PublishedFactoryResults(function);
  return results.empty()?nullptr:results.front();
}

const clang::CXXRecordDecl *PublishedClosureResult(const clang::FunctionDecl *function) {
  const auto *record=llvm::dyn_cast_or_null<clang::CXXRecordDecl>(PublishedFactoryResult(function));
  return record && record->isLambda() ? record : nullptr;
}

bool HasDeclarationLocalFactoryResult(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Finder:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitTagDecl(clang::TagDecl *tag) override {
        if(const auto *record=llvm::dyn_cast<clang::CXXRecordDecl>(tag);record && record->isLambda())return true;
        for (const auto *scope=tag->getDeclContext();scope;scope=scope->getParent())
          if (const auto *owner=llvm::dyn_cast<clang::FunctionDecl>(scope)) {
            const auto *result=PublishedFactoryResult(owner);
            found |= (result && result->getCanonicalDecl()==tag->getCanonicalDecl()) ||
                (!result && owner->isTemplated() && IsPublishedDeducedFactory(owner));
            break;
          }
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

// Public projections must retain the complete nominal factory origin, not only
// an anonymous spelling or a layout shared by unrelated local declarations.
bool GenericFactoryBindings(const clang::FunctionDecl *function,std::string &key) {
  const auto &context=function->getASTContext();
  auto add=[&](llvm::StringRef value){key+=std::to_string(value.size())+":"+value.str();};
  if(const auto *arguments=function->getTemplateSpecializationArgs()) {
    add("function");
    for(const auto &argument:arguments->asArray())
      if(!GenericArgumentKey(argument,context,key))return false;
  }
  for(const auto *scope=function->getDeclContext();scope;scope=scope->getParent())
    if(const auto *parent=llvm::dyn_cast<clang::ClassTemplateSpecializationDecl>(scope)) {
      if(parent->isDependentContext())return false;
      add(ReadInterfaceDeclarationStableId(parent->getSpecializedTemplate()));
      for(const auto &argument:parent->getTemplateArgs().asArray())
        if(!GenericArgumentKey(argument,context,key))return false;
    }
  for(const auto *scope=function->getDeclContext();scope;scope=scope->getParent())
    if(const auto *enclosing=llvm::dyn_cast<clang::FunctionDecl>(scope))
      if(const auto *arguments=enclosing->getTemplateSpecializationArgs()) {
        add("enclosing-function");add(ReadInterfaceDeclarationStableId(enclosing));
        for(const auto &argument:arguments->asArray())
          if(!GenericArgumentKey(argument,context,key))return false;
      }
  return true;
}

bool IsWithinFactoryResult(const clang::TagDecl *tag,const clang::TagDecl *result) {
  if(!result)return false;
  for(const clang::DeclContext *scope=tag;scope;scope=scope->getParent()) {
    const auto *enclosing=llvm::dyn_cast<clang::TagDecl>(scope);
    if(!enclosing)return false;
    if(enclosing->getCanonicalDecl()==result->getCanonicalDecl())return true;
  }
  return false;
}

const clang::TagDecl *FactoryResultTagRoot(const clang::FunctionDecl *function,const clang::TagDecl *tag) {
  for(const auto *result:PublishedFactoryResults(function))
    if(IsWithinFactoryResult(tag,result))return result;
  return nullptr;
}

std::string FactoryTagPath(const clang::TagDecl *tag,const clang::TagDecl *root,const clang::ASTContext &context) {
  std::string path;
  for(const clang::DeclContext *scope=tag;scope;scope=scope->getParent()) {
    const auto *part=llvm::cast<clang::TagDecl>(scope);
    const auto name=std::to_string(static_cast<unsigned>(part->getTagKind()))+":"+
        part->getNameAsString()+":"+std::to_string(context.getManglingNumber(part));
    path+=std::to_string(name.size())+":"+name;
    if(part->getCanonicalDecl()==root->getCanonicalDecl())break;
  }
  return path;
}

const clang::VarDecl *InlineClosureObjectOrigin(const clang::TagDecl *tag) {
  const auto *record=llvm::dyn_cast_or_null<clang::CXXRecordDecl>(tag);
  if(!record)return nullptr;
  // Nested record types belong to the same emitted object definition. Keep
  // their lexical paths distinct in identity instead of treating them as
  // independent top-level declarations.
  if(!record->isLambda() && !IsTopLevel(record)) {
    const auto *outer=record;
    unsigned depth=32;
    while(depth--)
      if(const auto *parent=llvm::dyn_cast<clang::CXXRecordDecl>(outer->getDeclContext()))outer=parent;
      else return outer==record ? nullptr : InlineClosureObjectOrigin(outer);
    return nullptr;
  }
  const clang::VarDecl *object=nullptr;
  if(record->isLambda())object=llvm::dyn_cast_or_null<clang::VarDecl>(record->getLambdaContextDecl());
  else {
    if(record->getIdentifier() || record->getTypedefNameForAnonDecl() || !IsTopLevel(record) ||
        !record->isCompleteDefinition() || !record->isTriviallyCopyable() || !record->hasTrivialDestructor())return nullptr;
    unsigned work=1024;
    auto immutable=[&](auto &&self,const clang::CXXRecordDecl *current,unsigned depth)->bool {
      if(!current || depth==32 || !work-- || !current->isCompleteDefinition() ||
          !current->isTriviallyCopyable() || !current->hasTrivialDestructor())return false;
      for(const auto &base:current->bases())
        if(!self(self,base.getType()->getAsCXXRecordDecl(),depth+1))return false;
      for(const auto *field:current->fields()) {
        if(!work-- || field->isMutable())return false;
        auto type=field->getType();
        while(const auto *array=current->getASTContext().getAsArrayType(type)) {
          if(!work--)return false;
          type=array->getElementType();
        }
        if(const auto *nested=type->getAsCXXRecordDecl())
          if(!self(self,nested,depth+1))return false;
      }
      return true;
    };
    if(!immutable(immutable,record,0))return nullptr;
    unsigned remaining=32;
    for(const clang::Decl *next=record->getNextDeclInContext();next && remaining--;next=next->getNextDeclInContext()) {
      const auto *candidate=llvm::dyn_cast<clang::VarDecl>(next);
      if(candidate && candidate->getType()->getAsCXXRecordDecl() &&
          candidate->getType()->getAsCXXRecordDecl()->getCanonicalDecl()==record->getCanonicalDecl() &&
          candidate->isInline() && candidate->getType().isConstQualified() &&
          !candidate->getType().isVolatileQualified() &&
          (candidate->isConstexpr() || candidate->hasConstantInitialization())) {
        object = candidate;
        break;
      }
    }
  }
  if(!object || !(object=object->getDefinition()) || !object->isInline() ||
      (record->isLambda() && !object->isExternallyVisible()) || !object->hasInit() ||
      (!IsTopLevel(object) && (!object->isStaticDataMember() ||
       !IsPublishedType(llvm::cast<clang::CXXRecordDecl>(object->getDeclContext())) ||
       object->getDeclContext()->isDependentContext())) ||
      object->getType()->isDependentType() || object->getDescribedVarTemplate() ||
      llvm::isa<clang::VarTemplateSpecializationDecl>(object) || !PublishesVariableInitializer(object))return nullptr;
  if(!record->isLambda())return object;
  const auto *initializer=llvm::dyn_cast<clang::LambdaExpr>(object->getInit()->IgnoreImplicit());
  return initializer && initializer->getLambdaClass()->getCanonicalDecl()==record->getCanonicalDecl()?object:nullptr;
}

const clang::FunctionDecl *FactoryResultOrigin(const clang::TagDecl *tag) {
  for(const auto *scope=tag->getDeclContext();scope;scope=scope->getParent())
    if(const auto *function=llvm::dyn_cast<clang::FunctionDecl>(scope)) {
      const clang::FunctionDecl *closure_owner=nullptr;
      const clang::VarDecl *closure_object=nullptr;
      if(const auto *method=llvm::dyn_cast<clang::CXXMethodDecl>(function)) {
        if(method->getParent()->isLambda() || IsExpressionLocalTag(method->getParent()) || InlineClosureObjectOrigin(method->getParent())) {
          closure_owner=FactoryResultOrigin(method->getParent());
          closure_object=InlineClosureObjectOrigin(method->getParent());
          if(!closure_owner && !closure_object)return nullptr;
        }
      } else if(!IsTopLevel(function))return nullptr;
      const auto *result=FactoryResultTagRoot(function,tag);
      if(!result ||
          function->getType()->isDependentType() || (!closure_owner && !closure_object && !function->isExternallyVisible()))return nullptr;
      bool bound=closure_owner || closure_object || !ReadNativeSymbolName(function).empty();
      if(const auto *primary=function->getPrimaryTemplate())
        bound |= !ReadNativeSymbolName(primary).empty() || !ReadNativeSymbolName(primary->getTemplatedDecl()).empty();
      if(const auto *owner=TemplatePublicationOwner(function))bound |= !ReadNativeSymbolName(owner).empty();
      std::string bindings;
      return bound && GenericFactoryBindings(function,bindings) ? function : nullptr;
    }
  return nullptr;
}

std::string FactoryOriginKey(const clang::FunctionDecl *function) {
  if(const auto *method=llvm::dyn_cast<clang::CXXMethodDecl>(function);
      method && (method->getParent()->isLambda() || IsExpressionLocalTag(method->getParent()))) {
    const auto *owner=FactoryResultOrigin(method->getParent());
    const auto *object=InlineClosureObjectOrigin(method->getParent());
    if(!owner && !object)return {};
    std::string bindings;if(owner)GenericFactoryBindings(owner,bindings);
    const auto variable=object?ReadInterfaceDeclarationStableId(object):std::string{};
    const auto parent=owner?FactoryOriginKey(owner)
        : ":inline-closure-object="+std::to_string(variable.size())+":"+variable;
    std::string key=std::to_string(parent.size())+":"+parent+":local-call:"+std::to_string(bindings.size())+":"+bindings;
    if(method->getParent()->isLambda())return key+":closure";
    const auto path=FactoryTagPath(method->getParent(),FactoryResultTagRoot(owner,method->getParent()),function->getASTContext());
    key+=":record="+std::to_string(path.size())+":"+path;
    const auto name=method->getNameAsString();key+=":member="+std::to_string(name.size())+":"+name;
    key+=":cv="+std::to_string(method->getMethodQualifiers().getAsOpaqueValue())+":ref="+std::to_string(method->getRefQualifier());
    for(const auto *parameter:function->parameters()) {
      const auto type=CanonicalType(parameter->getType(),function->getASTContext());
      key+=std::to_string(type.size())+":"+type;
    }
    return key;
  }
  return ReadInterfaceDeclarationStableId(function);
}

std::string FactoryTypeKey(clang::QualType type,const clang::ASTContext &context,FactoryTypeFeatures *features) {
  struct Origins:clang::DynamicRecursiveASTVisitor,FactoryTypeFeatures {
    const clang::ASTContext &context;
    std::string key;
    explicit Origins(const clang::ASTContext &context):context(context) {}
    bool TraverseType(clang::QualType type,bool traverse_qualifier=true) override {
      return type.isNull() || clang::DynamicRecursiveASTVisitor::TraverseType(type.getCanonicalType(),traverse_qualifier);
    }
    bool TraverseTemplateArgument(const clang::TemplateArgument &argument) override {
      if(argument.getKind()==clang::TemplateArgument::StructuralValue)
        return TraverseType(argument.getStructuralValueType());
      if(argument.getKind()==clang::TemplateArgument::Declaration) {
        if(const auto *object=llvm::dyn_cast<clang::TemplateParamObjectDecl>(argument.getAsDecl()))
          return TraverseType(object->getType());
        return TraverseType(argument.getParamTypeForDecl());
      }
      return clang::DynamicRecursiveASTVisitor::TraverseTemplateArgument(argument);
    }
    bool VisitTagType(clang::TagType *type) override {
      const auto *tag=type->getDecl();
      if(const auto *object=InlineClosureObjectOrigin(tag)) {
        const auto owner=ReadInterfaceDeclarationStableId(object);
        auto identity=":inline-closure-object="+std::to_string(owner.size())+":"+owner;
        const auto *root=object->getType()->getAsCXXRecordDecl();
        if(!root->isLambda() && tag->getCanonicalDecl()!=root->getCanonicalDecl()) {
          nested=true;identity+=":lexical="+FactoryTagPath(tag,root,context);
        }
        key+=std::to_string(identity.size())+":"+identity;
      }
      if(const auto *factory=FactoryResultOrigin(tag)) {
        if(const auto *record=llvm::dyn_cast<clang::CXXRecordDecl>(tag))closure |= record->isLambda();
        if(const auto *method=llvm::dyn_cast<clang::CXXMethodDecl>(factory))lambda_result |= method->getParent()->isLambda();
        const auto owner=FactoryOriginKey(factory);
        auto identity=owner+":kind="+std::to_string(static_cast<unsigned>(tag->getTagKind()))+
            ":name="+tag->getNameAsString()+":discriminator="+std::to_string(context.getManglingNumber(tag));
        const auto *result=FactoryResultTagRoot(factory,tag);
        if(tag->getCanonicalDecl()!=result->getCanonicalDecl()) {
          nested=true;identity+=":lexical="+FactoryTagPath(tag,result,context);
        }
        const auto *direct=factory->getReturnType()->getAsTagDecl();
        nested |= !direct || direct->getCanonicalDecl()!=result->getCanonicalDecl();
        if(const auto *method=llvm::dyn_cast<clang::CXXMethodDecl>(factory))
          nested |= IsExpressionLocalTag(method->getParent()) && !method->getParent()->isLambda();
        std::string bindings;
        if(!GenericFactoryBindings(factory,bindings))return false;
        if(!bindings.empty()){generic=true;identity+=":bindings="+bindings;}
        key+=std::to_string(identity.size())+":"+identity;
      }
      if(const auto *specialization=llvm::dyn_cast<clang::ClassTemplateSpecializationDecl>(tag))
        for(const auto &argument:specialization->getTemplateArgs().asArray())TraverseTemplateArgument(argument);
      return true;
    }
  } visitor(context);
  if(!type.isNull())visitor.TraverseType(type.getCanonicalType());
  if(features) {
    features->generic |= visitor.generic;
    features->closure |= visitor.closure;
    features->lambda_result |= visitor.lambda_result;
    features->nested |= visitor.nested;
  }
  return visitor.key;
}

bool HasOnlyPublishedUnnamedTypes(clang::QualType type) {
  struct Qualified:clang::DynamicRecursiveASTVisitor {
    bool valid=true;
    bool TraverseType(clang::QualType type,bool traverse_qualifier=true) override {
      return type.isNull() || clang::DynamicRecursiveASTVisitor::TraverseType(type.getCanonicalType(),traverse_qualifier);
    }
    bool TraverseTemplateArgument(const clang::TemplateArgument &argument) override {
      if(argument.getKind()==clang::TemplateArgument::StructuralValue)
        return TraverseType(argument.getStructuralValueType());
      if(argument.getKind()==clang::TemplateArgument::Declaration) {
        if(const auto *object=llvm::dyn_cast<clang::TemplateParamObjectDecl>(argument.getAsDecl()))
          return TraverseType(object->getType());
        return TraverseType(argument.getParamTypeForDecl());
      }
      return clang::DynamicRecursiveASTVisitor::TraverseTemplateArgument(argument);
    }
    bool VisitTagType(clang::TagType *type) override {
      const auto *tag=type->getDecl();
      if(IsExpressionLocalTag(tag) || (!tag->getIdentifier() && !tag->getTypedefNameForAnonDecl()))
        valid &= (NativeUnnamedEnumeration(tag) && IsPublishedType(tag) && !IsExpressionLocalTag(tag)) ||
            FactoryResultOrigin(tag)!=nullptr || InlineClosureObjectOrigin(tag)!=nullptr || !UnnamedTemplateTagKey(tag,tag->getASTContext()).empty();
      if(const auto *specialization=llvm::dyn_cast<clang::ClassTemplateSpecializationDecl>(tag))
        for(const auto &argument:specialization->getTemplateArgs().asArray())TraverseTemplateArgument(argument);
      return true;
    }
  } visitor;
  visitor.TraverseType(type);return visitor.valid;
}

bool HasFactoryTemplateArgument(const clang::TemplateArgument &argument,const clang::ASTContext &context,FactoryTypeFeatures *features) {
  if(argument.getKind()==clang::TemplateArgument::Type)
    return !FactoryTypeKey(argument.getAsType(),context,features).empty();
  bool found=false;
  if(argument.getKind()==clang::TemplateArgument::Pack)
    for(const auto &element:argument.pack_elements())found |= HasFactoryTemplateArgument(element,context,features);
  return found;
}

void ReadFactoryArgumentFeatures(const clang::TemplateArgument &argument,const clang::ASTContext &context,FactoryTypeFeatures &features) {
  clang::QualType type;
  if(argument.getKind()==clang::TemplateArgument::Type)type=argument.getAsType();
  else if(argument.getKind()==clang::TemplateArgument::StructuralValue)type=argument.getStructuralValueType();
  else if(argument.getKind()==clang::TemplateArgument::Declaration) {
    if(const auto *object=llvm::dyn_cast<clang::TemplateParamObjectDecl>(argument.getAsDecl()))type=object->getType();
  } else if(argument.getKind()==clang::TemplateArgument::Pack) {
    for(const auto &element:argument.pack_elements())ReadFactoryArgumentFeatures(element,context,features);
  }
  if(!type.isNull())FactoryTypeKey(type,context,&features);
}

bool HasFactoryValueArgument(const clang::TemplateArgument &argument,const clang::ASTContext &context) {
  if(argument.getKind()==clang::TemplateArgument::StructuralValue)
    return !FactoryTypeKey(argument.getStructuralValueType(),context).empty();
  if(argument.getKind()==clang::TemplateArgument::Declaration)
    if(const auto *object=llvm::dyn_cast<clang::TemplateParamObjectDecl>(argument.getAsDecl()))
      return !FactoryTypeKey(object->getType(),context).empty();
  if(argument.getKind()==clang::TemplateArgument::Pack)
    for(const auto &element:argument.pack_elements())
      if(HasFactoryValueArgument(element,context))return true;
  if(argument.getKind()==clang::TemplateArgument::Type)
    if(const auto *specialization=llvm::dyn_cast_or_null<clang::ClassTemplateSpecializationDecl>(argument.getAsType()->getAsCXXRecordDecl()))
      for(const auto &element:specialization->getTemplateArgs().asArray())
        if(HasFactoryValueArgument(element,context))return true;
  return false;
}

std::string FactoryDeclarationTypeKey(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return {};
  struct References:clang::DynamicRecursiveASTVisitor {
    std::string key;
    bool TraverseStmt(clang::Stmt *) override {return true;}
    bool TraverseDecl(clang::Decl *declaration) override {
      return !declaration || declaration->isImplicit() ||
          clang::DynamicRecursiveASTVisitor::TraverseDecl(declaration);
    }
    void Add(clang::QualType type,const clang::ASTContext &context) {
      const auto origins=FactoryTypeKey(type,context);
      if(!origins.empty())key+=std::to_string(origins.size())+":"+origins;
    }
    bool VisitValueDecl(clang::ValueDecl *declaration) override {
      Add(declaration->getType(),declaration->getASTContext());return true;
    }
    bool VisitTypedefNameDecl(clang::TypedefNameDecl *declaration) override {
      Add(declaration->getUnderlyingType(),declaration->getASTContext());return true;
    }
    bool VisitCXXRecordDecl(clang::CXXRecordDecl *declaration) override {
      if(declaration->isCompleteDefinition())
        for(const auto &base:declaration->bases())
          Add(base.getType(),declaration->getASTContext());
      return true;
    }
  } visitor;
  visitor.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));return visitor.key;
}

std::string UnnamedTemplateDeclarationTypeKey(const clang::NamedDecl *declaration) {
  if(llvm::isa<clang::NamespaceDecl>(declaration))return {};
  struct References:clang::DynamicRecursiveASTVisitor {
    std::string key;
    bool TraverseStmt(clang::Stmt *) override {return true;}
    bool TraverseDecl(clang::Decl *declaration) override {
      return !declaration || declaration->isImplicit() ||
          clang::DynamicRecursiveASTVisitor::TraverseDecl(declaration);
    }
    void Add(clang::QualType type,const clang::ASTContext &context) {
      const auto origins=UnnamedTemplateTypeKey(type,context);
      if(!origins.empty())key+=std::to_string(origins.size())+":"+origins;
    }
    bool VisitValueDecl(clang::ValueDecl *declaration) override {
      // The enclosing function type already binds each parameter. TypeLoc-only
      // parameter declarations are source sugar omitted by ASTImporter.
      if(!llvm::isa<clang::ParmVarDecl>(declaration))Add(declaration->getType(),declaration->getASTContext());
      return true;
    }
    void AddArgument(const clang::TemplateArgument &argument,const clang::ASTContext &context) {
      switch(argument.getKind()) {
      case clang::TemplateArgument::Type:Add(argument.getAsType(),context);break;
      case clang::TemplateArgument::Integral:Add(argument.getIntegralType(),context);break;
      case clang::TemplateArgument::NullPtr:Add(argument.getNullPtrType(),context);break;
      case clang::TemplateArgument::Expression:Add(argument.getAsExpr()->getType(),context);break;
      case clang::TemplateArgument::StructuralValue:Add(argument.getStructuralValueType(),context);break;
      case clang::TemplateArgument::Declaration:Add(argument.getParamTypeForDecl(),context);break;
      case clang::TemplateArgument::Template:case clang::TemplateArgument::TemplateExpansion:
        if(const auto *pattern=argument.getAsTemplateOrTemplatePattern().getAsTemplateDecl()) {
          const auto *record=llvm::dyn_cast<clang::ClassTemplateDecl>(pattern);
          const auto *owner=record?record->getTemplatedDecl():llvm::dyn_cast<clang::CXXRecordDecl>(pattern->getDeclContext());
          const auto origin=UnnamedTemplateRecordKey(owner,context);
          if(!origin.empty())key+=std::to_string(origin.size())+":"+origin;
        }
        break;
      default:break;
      }
    }
    bool VisitTemplateTypeParmDecl(clang::TemplateTypeParmDecl *declaration) override {
      if(declaration->hasDefaultArgument())AddArgument(declaration->getDefaultArgument().getArgument(),declaration->getASTContext());
      return true;
    }
    bool VisitNonTypeTemplateParmDecl(clang::NonTypeTemplateParmDecl *declaration) override {
      if(declaration->hasDefaultArgument())AddArgument(declaration->getDefaultArgument().getArgument(),declaration->getASTContext());
      return true;
    }
    bool VisitTemplateTemplateParmDecl(clang::TemplateTemplateParmDecl *declaration) override {
      if(declaration->hasDefaultArgument())AddArgument(declaration->getDefaultArgument().getArgument(),declaration->getASTContext());
      return true;
    }
    bool VisitObjCMethodDecl(clang::ObjCMethodDecl *declaration) override {
      Add(declaration->getReturnType(),declaration->getASTContext());
      for(const auto *parameter:declaration->parameters())Add(parameter->getType(),declaration->getASTContext());
      return true;
    }
    bool VisitObjCPropertyDecl(clang::ObjCPropertyDecl *declaration) override {
      Add(declaration->getType(),declaration->getASTContext());return true;
    }
    bool VisitTypedefNameDecl(clang::TypedefNameDecl *declaration) override {
      Add(declaration->getUnderlyingType(),declaration->getASTContext());return true;
    }
    bool VisitCXXRecordDecl(clang::CXXRecordDecl *declaration) override {
      if(declaration->isCompleteDefinition())
        for(const auto &base:declaration->bases())
          Add(base.getType(),declaration->getASTContext());
      return true;
    }
  } visitor;
  visitor.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));return visitor.key;
}

bool HasDeclarationInlineClosureObject(const clang::NamedDecl *declaration) {
  return FactoryDeclarationTypeKey(declaration).find(":inline-closure-object=")!=std::string::npos;
}

bool HasDeclarationFactoryTypeProjection(const clang::NamedDecl *declaration) {
  return !FactoryDeclarationTypeKey(declaration).empty();
}

bool HasDeclarationClosureFactory(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Finder:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override {
        for (const auto *scope=expression->getLambdaClass()->getDeclContext();scope;scope=scope->getParent())
          if (const auto *owner=llvm::dyn_cast<clang::FunctionDecl>(scope)) {
            found |= PublishedClosureResult(owner)==expression->getLambdaClass();break;
          }
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationEffectfulLambda(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct Finder:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override {
        const auto effects=ReadCanonicalFunctionEffects(expression->getCallOperator()->getType(),expression->getLambdaClass()->getASTContext());
        found |= effects.is_async || effects.is_throwing;return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasDeclarationConcept(const clang::NamedDecl *declaration) {
  if (llvm::isa<clang::ConceptDecl>(declaration)) return true;
  struct References : clang::DynamicRecursiveASTVisitor {
    bool found = false;
    bool TraverseConceptReference(clang::ConceptReference *reference) override {
      if (!reference) return true;
      found = true;
      return clang::DynamicRecursiveASTVisitor::TraverseConceptReference(reference);
    }
  } visitor;
  if (llvm::isa<clang::TemplateDecl>(declaration) ||
      (llvm::isa<clang::CXXRecordDecl>(declaration) &&
       HasDirectMemberTemplates(llvm::cast<clang::CXXRecordDecl>(declaration)))) {
    visitor.TraverseDecl(const_cast<clang::NamedDecl *>(declaration));
    if (const auto *pattern=llvm::dyn_cast<clang::ClassTemplateDecl>(declaration))
      for (const auto *specialization:PublishedClassSpecializations(pattern))
        visitor.TraverseDecl(const_cast<clang::ClassTemplateSpecializationDecl *>(specialization));
    if (const auto *pattern=llvm::dyn_cast<clang::VarTemplateDecl>(declaration))
      for (const auto *partial:PublishedVariablePartials(pattern))
        visitor.TraverseDecl(const_cast<clang::VarTemplatePartialSpecializationDecl *>(partial));
    for (auto *member:ClosedParentMemberSpecializations(declaration)) visitor.TraverseDecl(member);
    for (auto *pattern:ClosedParentPatterns(declaration)) visitor.TraverseDecl(pattern);
    for (auto *definition:DetachedCallableTemplateDefinitions(declaration)) visitor.TraverseDecl(definition);
    for (auto *definition:DetachedStaticDataTemplateDefinitions(declaration)) visitor.TraverseDecl(definition);
    for (auto *definition:DetachedNestedTemplateDefinitions(declaration)) visitor.TraverseDecl(definition);
    for (auto *specialization:ConcreteMemberClassSpecializations(declaration)) visitor.TraverseDecl(specialization);
    for (auto *specialization:ConcreteMemberFunctionSpecializations(declaration))
      if (specialization->isInlined()) visitor.TraverseDecl(specialization);
    for (auto *specialization:ConcreteMemberVariableSpecializations(declaration))
      if (PublishesVariableInitializer(specialization)) visitor.TraverseDecl(specialization);
    return visitor.found;
  }
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    References references;
    references.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return references.found;
  });
}

bool HasDeclarationGenericLambda(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    LambdaExpressionFinder finder;
    finder.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return finder.generic;
  });
}

class LocalExpressionFinder final : public clang::DynamicRecursiveASTVisitor {
public:
  bool VisitBlockExpr(clang::BlockExpr *) override { blocks = true; return true; }
  bool VisitExpr(clang::Expr *expression) override {
    // Heap-copy and stable member/index value recipes also occur without a
    // literal BlockExpr, including source-free C bodies and consumed arguments.
    // Uninstantiated constructor initializers can contain an untyped
    // ParenListExpr. Its children still need visiting for Block values.
    const auto type = expression->getType();
    blocks |= !type.isNull() && type->isBlockPointerType();return true;
  }
  bool VisitVarDecl(clang::VarDecl *variable) override {
    blocks |= variable->hasAttr<clang::BlocksAttr>(); return true;
  }
  bool VisitStmtExpr(clang::StmtExpr *) override { statements = true; return true; }
  bool VisitTagDecl(clang::TagDecl *declaration) override {
    const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(declaration);
    const bool local=IsExpressionLocalTag(declaration) && !(record && record->isLambda());
    types |= local;
    unnamed_types |= local && !declaration->getIdentifier();
    union_types |= local && record && record->isUnion();
    return true;
  }
  bool blocks = false;
  bool statements = false;
  bool types = false;
  bool unnamed_types = false;
  bool union_types = false;
};
bool HasDeclarationLocalType(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    LocalExpressionFinder finder;
    finder.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return finder.types;
  });
}
bool ContainsUnnamedLocalType(const clang::Stmt *statement) {
  LocalExpressionFinder finder;
  finder.TraverseStmt(const_cast<clang::Stmt *>(statement));
  return finder.unnamed_types;
}
bool HasDeclarationUnnamedLocalType(const clang::NamedDecl *declaration) {
  return HasPublishedExpression(declaration,ContainsUnnamedLocalType);
}
bool HasDeclarationUnionValue(const clang::NamedDecl *declaration) {
  if (const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(declaration);
      record && record->isUnion()) return true;
  return HasPublishedExpression(declaration, [](const clang::Stmt *statement) {
    LocalExpressionFinder finder;
    finder.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return finder.union_types;
  });
}
bool HasDeclarationLocalExpression(const clang::NamedDecl *declaration, bool block) {
  return HasPublishedExpression(declaration, [=](const clang::Stmt *statement) {
    LocalExpressionFinder finder;
    finder.TraverseStmt(const_cast<clang::Stmt *>(statement));
    return block ? finder.blocks : finder.statements;
  });
}

class ThreadLocalFinder final : public clang::DynamicRecursiveASTVisitor {
public:
  bool VisitVarDecl(clang::VarDecl *variable) override {
    found |= variable->getTLSKind() != clang::VarDecl::TLS_None;
    return true;
  }
  bool found = false;
};
bool HasDeclarationThreadLocal(const clang::NamedDecl *declaration) {
  if (const auto *pattern=llvm::dyn_cast<clang::FunctionTemplateDecl>(declaration))
    return HasDeclarationThreadLocal(pattern->getTemplatedDecl());
  if (const auto *pattern=llvm::dyn_cast<clang::VarTemplateDecl>(declaration)) {
    for (const auto *partial:PublishedVariablePartials(pattern))
      if (HasDeclarationThreadLocal(partial)) return true;
    return HasDeclarationThreadLocal(pattern->getTemplatedDecl());
  }
  if (const auto *pattern=llvm::dyn_cast<clang::ClassTemplateDecl>(declaration)) {
    for (const auto *specialization:PublishedClassSpecializations(pattern))
      if (HasDeclarationThreadLocal(specialization)) return true;
    return HasDeclarationThreadLocal(pattern->getTemplatedDecl());
  }
  if (const auto *variable = llvm::dyn_cast<clang::VarDecl>(declaration))
    return variable->getTLSKind() != clang::VarDecl::TLS_None;
  if (const auto *function = llvm::dyn_cast<clang::FunctionDecl>(declaration);
      PublishesFunctionBody(function)) {
    if (const auto *definition = function->getDefinition()) {
      ThreadLocalFinder finder;
      finder.TraverseStmt(definition->getBody());
      if (finder.found) return true;
    }
  }
  if (const auto *record = llvm::dyn_cast<clang::CXXRecordDecl>(declaration);
      record && record->getDefinition())
    for (const auto *member : record->getDefinition()->decls()) {
      if (member->isImplicit() || llvm::isa<clang::VarTemplateSpecializationDecl>(member)) continue;
      if (const auto *function=llvm::dyn_cast<clang::FunctionDecl>(member);
          function && function->getTemplateSpecializationKind()==clang::TSK_ImplicitInstantiation) continue;
      if (const auto *specialization=llvm::dyn_cast<clang::ClassTemplateSpecializationDecl>(member);
          specialization && specialization->getSpecializationKind()==clang::TSK_ImplicitInstantiation) continue;
      if (const auto *named=llvm::dyn_cast<clang::NamedDecl>(member))
        if (llvm::isa<clang::VarDecl,clang::FunctionDecl,clang::TemplateDecl,clang::CXXRecordDecl>(named) &&
            HasDeclarationThreadLocal(named)) return true;
    }
  return false;
}

bool HasTemplateTemplateParameters(const clang::TemplateParameterList *parameters) {
  return llvm::any_of(*parameters,[](const auto *parameter) {
    return llvm::isa<clang::TemplateTemplateParmDecl>(parameter);
  });
}
bool HasDeclarationTemplateTemplateParameters(const clang::NamedDecl *declaration) {
  if (!declaration) return false;
  if (const auto *partial=llvm::dyn_cast<clang::VarTemplatePartialSpecializationDecl>(declaration))
    if (HasTemplateTemplateParameters(partial->getTemplateParameters())) return true;
  if (const auto *pattern=llvm::dyn_cast<clang::VarTemplateDecl>(declaration))
    for (const auto *partial:PublishedVariablePartials(pattern))
      if (HasDeclarationTemplateTemplateParameters(partial)) return true;
  if (const auto *partial=llvm::dyn_cast<clang::ClassTemplatePartialSpecializationDecl>(declaration))
    if (HasTemplateTemplateParameters(partial->getTemplateParameters())) return true;
  if (const auto *pattern=llvm::dyn_cast<clang::ClassTemplateDecl>(declaration))
    for (const auto *specialization:PublishedClassSpecializations(pattern))
      if (HasDeclarationTemplateTemplateParameters(specialization)) return true;
  if (const auto *pattern=llvm::dyn_cast<clang::TemplateDecl>(declaration)) {
    if (HasTemplateTemplateParameters(pattern->getTemplateParameters())) return true;
    return HasDeclarationTemplateTemplateParameters(pattern->getTemplatedDecl());
  }
  if (const auto *record=llvm::dyn_cast<clang::CXXRecordDecl>(declaration);
      record && record->getDefinition())
    for (const auto *member:record->getDefinition()->decls()) {
      if (member->isImplicit() || llvm::isa<clang::VarTemplateSpecializationDecl>(member)) continue;
      if (const auto *function=llvm::dyn_cast<clang::FunctionDecl>(member);
          function && function->getTemplateSpecializationKind()==clang::TSK_ImplicitInstantiation) continue;
      if (const auto *specialization=llvm::dyn_cast<clang::ClassTemplateSpecializationDecl>(member);
          specialization && specialization->getSpecializationKind()==clang::TSK_ImplicitInstantiation) continue;
      if (const auto *named=llvm::dyn_cast<clang::NamedDecl>(member))
        if (HasDeclarationTemplateTemplateParameters(named)) return true;
    }
  return HasPublishedExpression(declaration,[](const clang::Stmt *statement) {
    struct References:clang::DynamicRecursiveASTVisitor {
      bool found=false;
      bool VisitLambdaExpr(clang::LambdaExpr *expression) override {
        if (const auto *pattern=expression->getCallOperator()->getDescribedFunctionTemplate())
          found |= HasTemplateTemplateParameters(pattern->getTemplateParameters());
        return true;
      }
      bool VisitDeclRefExpr(clang::DeclRefExpr *expression) override {
        if (const auto *function=llvm::dyn_cast<clang::FunctionDecl>(expression->getDecl()))
          if (const auto *arguments=function->getTemplateSpecializationArgs())
            for (const auto &argument:arguments->asArray())
              found |= argument.getKind()==clang::TemplateArgument::Template;
        return true;
      }
      bool VisitTemplateSpecializationType(clang::TemplateSpecializationType *type) override {
        for (const auto &argument:type->template_arguments())
          found |= argument.getKind()==clang::TemplateArgument::Template;
        return true;
      }
    } visitor;
    visitor.TraverseStmt(const_cast<clang::Stmt *>(statement));return visitor.found;
  });
}

bool HasClassLifecycle(const clang::CXXRecordDecl *record) {
  if (!record || !record->isCompleteDefinition())
    return false;
  if (record->isDynamicClass() || record->hasAttr<clang::FinalAttr>() ||
      record->getNumBases() != 0 ||
      record->hasUserDeclaredConstructor() ||
      record->hasUserDeclaredDestructor() ||
      record->hasUserDeclaredCopyAssignment() ||
      record->hasUserDeclaredMoveAssignment())
    return true;
  for (const auto *member : record->decls())
    if (!member->isImplicit()) {
      if (const auto *field = llvm::dyn_cast<clang::FieldDecl>(member)) {
        if (field->getAccess() != clang::AS_public || field->isMutable())
          return true;
      } else if (const auto *method =
                     llvm::dyn_cast<clang::CXXMethodDecl>(member))
        if (method->getAccess() != clang::AS_public || method->isDeleted() ||
            llvm::isa<clang::CXXConversionDecl>(method))
          return true;
    }
  return false;
}

bool HasClassStructure(const clang::CXXRecordDecl *record) {
  if (!record || !record->isCompleteDefinition())
    return false;
  if (record->isDynamicClass() || record->getNumBases() != 0)
    return true;
  for (const auto *method : record->methods())
    if (!method->isImplicit() && method->getMostRecentDecl()->isDefaulted() &&
        !IsInClassDefaultedComparison(method))
      return true;
  return false;
}

bool IsSupportedDefaultedSpecialMember(const clang::CXXMethodDecl *method) {
  if (!method)
    return false;
  method = method->getMostRecentDecl();
  const auto effects =
      ReadCanonicalFunctionEffects(method->getType(), method->getASTContext());
  return !effects.is_async && !effects.is_throwing &&
         method->isExplicitlyDefaulted() &&
         (llvm::isa<clang::CXXConstructorDecl, clang::CXXDestructorDecl>(
              method) ||
          method->isCopyAssignmentOperator() ||
          method->isMoveAssignmentOperator());
}

bool IsOutOfLineDefaultedDefinition(const clang::NamedDecl *declaration) {
  const auto *method = llvm::dyn_cast<clang::CXXMethodDecl>(declaration);
  return method && method->isExplicitlyDefaulted() && method->isOutOfLine() &&
         IsSupportedDefaultedSpecialMember(method);
}

std::string RecordLayoutIdentity(const clang::RecordDecl *record,
                                const clang::ASTContext &context) {
  std::string text;
  llvm::raw_string_ostream out(text);
  out << "record{";
  if (llvm::isa<clang::CXXRecordDecl>(record) && record->isUnion())
    out << "union=1;";
  if (record->isCompleteDefinition()) {
    const auto &layout = context.getASTRecordLayout(record);
    out << "size=" << layout.getSize().getQuantity() << ";align="
        << layout.getAlignment().getQuantity() << ';';
    unsigned index = 0;
    for (const auto *field : record->fields()) {
      out << "field=" << (field->getIdentifier()
                                ? field->getNameAsString()
                                : std::string("<anonymous>"))
          << ':' << CanonicalType(field->getType(), context) << '@'
          << layout.getFieldOffset(index++);
      if (field->isBitField())
        out << ":bits=" << field->getBitWidthValue();
      out << ';';
    }
  } else {
    out << "incomplete;";
  }
  out << '}';
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      HasClassLifecycle(cxx)) {
    out << ";cxx-class-lifecycle:v1;trivial=" << cxx->isTrivial()
        << ";trivially-copyable=" << cxx->isTriviallyCopyable()
        << ";standard-layout=" << cxx->isStandardLayout()
        << ";register-passing=" << cxx->canPassInRegisters()
        << ";nontrivial-dtor-for-call="
        << cxx->hasNonTrivialDestructorForCall();
    for (const auto *field : cxx->fields())
      out << ";field-access=" << static_cast<unsigned>(field->getAccess())
          << ":mutable=" << field->isMutable();
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      HasClassStructure(cxx)) {
    out << ";cxx-class-structure:v1;aggregate=" << cxx->isAggregate()
        << ";empty=" << cxx->isEmpty();
    const auto &layout = context.getASTRecordLayout(cxx);
    for (const auto &base : cxx->bases()) {
      const auto *owner = base.getType()->getAsCXXRecordDecl();
      out << ";base=" << CanonicalType(base.getType(), context) << ":access="
          << (base.getAccessSpecifier() == clang::AS_public      ? "public"
              : base.getAccessSpecifier() == clang::AS_protected ? "protected"
                                                                 : "private")
          << ":virtual=" << base.isVirtual() << ":offset="
          << (base.isVirtual() ? layout.getVBaseClassOffset(owner)
                               : layout.getBaseClassOffset(owner))
                 .getQuantity();
    }
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition() &&
      (cxx->isDynamicClass() || cxx->hasAttr<clang::FinalAttr>())) {
    const auto &layout = context.getASTRecordLayout(cxx);
    out << ";cxx-class-dispatch:v1;dynamic=" << cxx->isDynamicClass()
        << ";rtti=" << context.getLangOpts().RTTI
        << ";polymorphic=" << cxx->isPolymorphic()
        << ";abstract=" << cxx->isAbstract()
        << ";final=" << cxx->hasAttr<clang::FinalAttr>()
        << ";nv-size=" << layout.getNonVirtualSize().getQuantity()
        << ";nv-align=" << layout.getNonVirtualAlignment().getQuantity()
        << ";primary-virtual=" << layout.isPrimaryBaseVirtual();
    if (const auto *primary = layout.getPrimaryBase())
      out << ";primary=" << ReadInterfaceDeclarationStableId(primary);
    // Include every transitive virtual base in native layout order, not only
    // the direct bases. This binds diamond sharing and receiver adjustments.
    for (const auto &base : cxx->vbases())
      out << ";vbase=" << CanonicalType(base.getType(), context) << ":offset="
          << layout.getVBaseClassOffset(base.getType()->getAsCXXRecordDecl())
                 .getQuantity();
    // Declaration order determines new virtual slots. The sidecar's sorted
    // declaration table alone cannot distinguish reordered virtual functions.
    for (const auto *method : cxx->methods())
      if (!method->isImplicit() && method->isVirtual())
        out << ";virtual-slot=" << ReadInterfaceDeclarationStableId(method);
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition()) {
    std::set<std::string> nested;
    for (const auto *member : cxx->decls())
      if (!member->isImplicit())
        if (const auto *type = llvm::dyn_cast<clang::TypeDecl>(member))
          nested.insert("nested-type=" + ReadInterfaceDeclarationStableId(type) +
                        ":kind=" + type->getDeclKindName() +
                        ":access=" + CxxAccessName(type->getAccess()) + ";");
    // Import dependencies can materialize nested types before their owner.
    // Unlike fields and virtual slots, nested type declaration order is not ABI.
    if (!nested.empty()) out << ";cxx-nested-types:v1;";
    for (const auto &type : nested) out << type;
    std::set<std::string> using_members;
    for (const auto *member:cxx->decls())
      if(const auto *using_decl=llvm::dyn_cast<clang::BaseUsingDecl>(member))
        using_members.insert(ReadInterfaceDeclarationStableId(using_decl)+
                             ":access="+CxxAccessName(using_decl->getAccess()));
    if(!using_members.empty()) out << ";cxx-using:v2;";
    for(const auto &member:using_members) out << "using=" << member << ';';
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition()) {
    std::set<std::string> expressions;
    for (const auto *field : cxx->fields())
      if (field->hasInClassInitializer())
        expressions.insert("field=" + ReadInterfaceDeclarationStableId(field) + ":" +
            DeclarationExpressionContract(field->getInClassInitializer(), context));
    for (const auto *method : cxx->methods())
      if (!method->isImplicit() && !TemplatePublicationOwner(method)) {
        unsigned index = 0;
        for (const auto *parameter : method->getMostRecentDecl()->parameters()) {
          if (parameter->hasDefaultArg() && !parameter->hasUninstantiatedDefaultArg())
            expressions.insert("method=" + ReadInterfaceDeclarationStableId(method) + ":" +
                std::to_string(index) + ":" +
                DeclarationExpressionContract(parameter->getDefaultArg(), context));
          ++index;
        }
      }
    if (!expressions.empty()) out << ";cxx-declaration-expressions:v1;";
    for (const auto &expression : expressions) out << expression << ';';
    std::set<std::string> definitions;
    for (const auto *method : cxx->methods())
      if (!method->isImplicit() && !TemplatePublicationOwner(method) && PublishesFunctionBody(method))
        definitions.insert(ReadInterfaceDeclarationStableId(method) + ":" +
                           FunctionDefinitionContract(method, context));
    for (const auto *member : cxx->decls())
      if (const auto *variable = llvm::dyn_cast<clang::VarDecl>(member);
          variable && variable->isStaticDataMember() && !TemplatePublicationOwner(variable))
        definitions.insert("static=" + ReadInterfaceDeclarationStableId(variable) +
            ":type=" + CanonicalType(variable->getType(), context) +
            ":inline=" + std::to_string(variable->isInline()) +
            ":constexpr=" + std::to_string(variable->isConstexpr()) +
            ":thread-storage=" + std::to_string(variable->getTSCSpec()) +
            ":access=" + CxxAccessName(variable->getAccess()) +
            ":init=" + (PublishesVariableInitializer(variable) && variable->hasInit()
                ? DeclarationExpressionContract(variable->getInit(), context) : "none"));
    if (!definitions.empty()) out << ";cxx-definitions:v1;";
    for (const auto &definition : definitions) out << "definition=" << definition << ';';
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition()) {
    std::set<std::string> friends;
    for (const auto *member : cxx->decls())
      if (const auto *friend_decl = llvm::dyn_cast<clang::FriendDecl>(member)) {
        if (const auto *type = friend_decl->getFriendType()) {
          friends.insert("type=" + CanonicalType(type->getType(), context));
        } else if(const auto *pattern=llvm::dyn_cast_or_null<clang::ClassTemplateDecl>(friend_decl->getFriendDecl())) {
          // Friendship grants access to a template identity and its head,
          // never recursively to its definition (which can name this class).
          friends.insert("class-template="+ReadInterfaceDeclarationStableId(pattern)+
              ":native="+ReadNativeSymbolName(pattern)+
              ":head="+FunctionTemplateHeadContract(pattern,context));
        } else if(const auto *pattern=llvm::dyn_cast_or_null<clang::FunctionTemplateDecl>(friend_decl->getFriendDecl())) {
          friends.insert("function-template="+ReadInterfaceDeclarationStableId(pattern)+
              ":contract="+DeclarationTypeIdentity(pattern,context));
        } else if (const auto *function = PublishedFriendFunction(friend_decl);
                   function && !IsInClassDefaultedComparison(function)) {
          function = function->getMostRecentDecl();
          friends.insert("function=" + ReadInterfaceDeclarationStableId(function) +
              ":type=" + CanonicalType(function->getType(), context) +
              ":inline=" + std::to_string(function->isInlined()) +
              ":constexpr=" + std::to_string(function->isConstexpr()) +
              ":consteval=" + std::to_string(function->isConsteval()) +
              ":deleted=" + std::to_string(function->isDeleted()) +
              ":lookup=" + std::to_string(function->getIdentifierNamespace()) +
              ":constraints=" + (function->getTrailingRequiresClause()?DeclarationExpressionContract(function->getTrailingRequiresClause().ConstraintExpr,context):"none") +
              ":body=" + (PublishesFunctionBody(function)
                  ? FunctionDefinitionContract(function, context) : "declaration"));
        }
      }
    if (!friends.empty()) out << ";cxx-friends:v3;";
    for (const auto &friend_identity : friends) out << "friend=" << friend_identity << ';';
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition()) {
    std::set<std::string> comparisons;
    auto add = [&](const clang::FunctionDecl *function) {
      if (IsInClassDefaultedComparison(function))
        comparisons.insert(ReadInterfaceDeclarationStableId(function) +
            ":operator=" + std::to_string(function->getOverloadedOperator()) +
            ":consteval=" + std::to_string(function->isConsteval()));
    };
    for (const auto *member : cxx->decls()) {
      if (const auto *function = llvm::dyn_cast<clang::FunctionDecl>(member)) add(function);
      if (const auto *friend_decl = llvm::dyn_cast<clang::FriendDecl>(member))
        add(llvm::dyn_cast_or_null<clang::FunctionDecl>(friend_decl->getFriendDecl()));
    }
    if (!comparisons.empty()) out << ";cxx-defaulted-comparisons:v1;";
    for (const auto &comparison : comparisons) out << "comparison=" << comparison << ';';
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition()) {
    std::set<std::string> defaulted;
    for (const auto *method : cxx->methods())
      if (!method->isImplicit() && IsOutOfLineDefaultedDefinition(method->getMostRecentDecl()))
        defaulted.insert(ReadInterfaceDeclarationStableId(method));
    if (!defaulted.empty()) out << ";cxx-out-of-line-defaulting:v1;";
    for (const auto &member : defaulted) out << "defaulted=" << member << ';';
  }
  if (const auto *cxx = llvm::dyn_cast<clang::CXXRecordDecl>(record);
      cxx && cxx->isCompleteDefinition()) {
    std::set<std::string> immediate;
    auto add = [&](const clang::FunctionDecl *function) {
      if (function && function->getMostRecentDecl()->isExplicitlyDefaulted() && function->isConsteval())
        immediate.insert(ReadInterfaceDeclarationStableId(function));
    };
    for (const auto *member : cxx->decls()) {
      add(llvm::dyn_cast<clang::FunctionDecl>(member));
      if (const auto *friend_decl = llvm::dyn_cast<clang::FriendDecl>(member))
        add(llvm::dyn_cast_or_null<clang::FunctionDecl>(friend_decl->getFriendDecl()));
    }
    if (!immediate.empty()) out << ";cxx-immediate-defaulting:v1;";
    for (const auto &member : immediate) out << "immediate=" << member << ';';
  }
  out.flush();
  return text;
}

std::string EnumIdentity(const clang::EnumDecl *enumeration,
                         const clang::ASTContext &context) {
  std::string text = "enum{" + CanonicalType(
      context.getCanonicalTagType(enumeration), context);
  text += std::string(";scoped=") +
          (enumeration->isScoped() ? "true" : "false") +
          ";fixed=" + (enumeration->isFixed() ? "true" : "false");
  // Integer representation participates in enum calling/layout ABI even when
  // the enumerator spellings and values are unchanged (for example short enums).
  if (!enumeration->getIntegerType().isNull())
    text += ";underlying=" + CanonicalType(enumeration->getIntegerType(), context);
  for (const auto *constant : enumeration->enumerators()) {
    llvm::SmallString<32> value;
    constant->getInitVal().toString(value, 10);
    text += ";" + constant->getNameAsString() + "=" + value.str().str();
  }
  return text + '}';
}

std::string ObjCMethodIdentity(const clang::ObjCMethodDecl *method,
                               const clang::ASTContext &context) {
  std::string text;
  llvm::raw_string_ostream out(text);
  out << (method->isInstanceMethod() ? "instance" : "class") << ':'
      << method->getSelector().getAsString() << "->"
      << CanonicalType(method->getReturnType(), context) << '(';
  for (unsigned i = 0; i < method->param_size(); ++i) {
    if (i) out << ',';
    out << CanonicalType(method->getParamDecl(i)->getType(), context);
    const auto lifetime = method->getParamDecl(i)->getType().getObjCLifetime();
    if (lifetime != clang::Qualifiers::OCL_None)
      out << "#lifetime=" << static_cast<unsigned>(lifetime);
  }
  out << ")";
  if (method->isVariadic()) out << ";variadic";
  if (method->isOptional()) out << ";optional";
  if (method->isDirectMethod()) out << ";dispatch=direct";
  if (!method->getObjC3FunctionType().isNull())
    out << ";callable=" << CanonicalType(method->getObjC3FunctionType(), context);
  const auto return_lifetime = method->getReturnType().getObjCLifetime();
  if (return_lifetime != clang::Qualifiers::OCL_None)
    out << ";return-lifetime=" << static_cast<unsigned>(return_lifetime);
  out.flush();
  return text;
}

std::string ObjCContainerIdentity(const clang::NamedDecl *declaration,
                                  const clang::ASTContext &context) {
  if (const auto *interface = llvm::dyn_cast<clang::ObjCInterfaceDecl>(declaration)) {
    std::string text = "objc-interface:" + interface->getNameAsString();
    if (const auto *superclass = interface->getSuperClass())
      text += ";super=" + superclass->getNameAsString();
    if (interface->hasAttr<clang::ObjCRootClassAttr>()) text += ";root-class";
    for (const auto *protocol : interface->protocols())
      text += ";protocol=" + protocol->getNameAsString();
    for (const auto *ivar : interface->ivars()) {
      text += ";ivar=" + ivar->getNameAsString() + ':' +
              CanonicalType(ivar->getType(), context) + "@" +
              std::to_string(static_cast<unsigned>(ivar->getAccessControl()));
      text += ivar->isBitField() ? ":bitfield=" + std::to_string(ivar->getBitWidthValue()) : ":ordinary";
    }
    if (const auto *parameters = interface->getTypeParamList()) {
      text += ";objc-generics:v1;count=" + std::to_string(parameters->size());
      for (const auto *parameter : *parameters) {
        text += ";parameter=" + std::to_string(parameter->getIndex()) + ":variance=" +
                std::to_string(static_cast<unsigned>(parameter->getVariance())) + ":bound=" +
                CanonicalType(parameter->getUnderlyingType(), context);
      }
    }
    if (const auto *superclass = interface->getSuperClassType()) {
      if (superclass->isSpecialized()) text += ";objc-specialized-superclass:v1;";
      text += ";super-type=" + CanonicalType(clang::QualType(superclass, 0), context);
    }
    return text;
  }
  if (const auto *protocol = llvm::dyn_cast<clang::ObjCProtocolDecl>(declaration)) {
    std::string text = "objc-protocol:" + protocol->getNameAsString();
    for (const auto *adopted : protocol->protocols())
      text += ";protocol=" + adopted->getNameAsString();
    return text;
  }
  if (const auto *category = llvm::dyn_cast<clang::ObjCCategoryDecl>(declaration)) {
    std::string text = "objc-category:" +
           (category->getClassInterface()
                ? category->getClassInterface()->getNameAsString()
                : std::string("<missing-class>")) +
           '(' + category->getNameAsString() + ')';
    if (!category->protocols().empty()) text += kObjCCategoryProtocolsMarker;
    for (const auto *protocol : category->protocols())
      text += ";protocol=" + protocol->getNameAsString();
    return text;
  }

  return {};
}

}  // namespace emission_detail

}  // namespace objc3::clang_foundation
