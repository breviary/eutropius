// Prints every use of a function, method, type, field or package variable of the module,
// as the type checker of Go sees it: file, line, name, target file, target line, kind.
package main

import (
	"fmt"
	"go/ast"
	"go/token"
	"go/types"
	"os"
	"path/filepath"
	"strings"

	"golang.org/x/tools/go/packages"
)

func main() {
	root, _ := filepath.Abs(os.Args[1])
	fset := token.NewFileSet()
	cfg := &packages.Config{Dir: root, Tests: true, Fset: fset, Mode: packages.NeedName | packages.NeedFiles | packages.NeedSyntax | packages.NeedTypes | packages.NeedTypesInfo | packages.NeedImports | packages.NeedDeps}
	pkgs, err := packages.Load(cfg, "./...")
	if err != nil {
		panic(err)
	}
	rel := func(p token.Pos) (string, int) {
		at := fset.Position(p)
		r, err := filepath.Rel(root, at.Filename)
		if err != nil || strings.HasPrefix(r, "..") {
			return "", 0
		}
		return filepath.ToSlash(r), at.Line
	}
	seen := map[string]bool{}
	bad := 0
	for _, p := range pkgs {
		bad += len(p.Errors)
		for _, f := range p.Syntax {
			name, _ := rel(f.Pos())
			if name == "" || seen[name] {
				continue
			}
			seen[name] = true
			fmt.Printf("F\t%s\n", name)
			called := map[*ast.Ident]bool{}
			ast.Inspect(f, func(n ast.Node) bool {
				if c, ok := n.(*ast.CallExpr); ok {
					x := ast.Unparen(c.Fun)
					switch i := x.(type) {
					case *ast.IndexExpr:
						x = i.X
					case *ast.IndexListExpr:
						x = i.X
					}
					switch i := x.(type) {
					case *ast.Ident:
						called[i] = true
					case *ast.SelectorExpr:
						called[i.Sel] = true
					}
				}
				return true
			})
			ast.Inspect(f, func(n ast.Node) bool {
				id, ok := n.(*ast.Ident)
				if !ok {
					return true
				}
				o := p.TypesInfo.Uses[id]
				if o == nil {
					return true
				}
				kind := ""
				switch v := o.(type) {
				case *types.Func:
					o = v.Origin()
					kind = "func"
				case *types.TypeName:
					if _, isP := v.Type().(*types.TypeParam); isP {
						return true
					}
					kind = "type"
				case *types.Var:
					v = v.Origin()
					o = v
					if v.IsField() {
						kind = "field"
					} else if v.Pkg() != nil && v.Parent() == v.Pkg().Scope() {
						kind = "var"
					} else {
						return true
					}
				case *types.Const:
					if v.Pkg() == nil || v.Parent() != v.Pkg().Scope() {
						return true
					}
					kind = "var"
				default:
					return true
				}
				tf, tl := rel(o.Pos())
				if !o.Pos().IsValid() {
					tf = ""
				}
				_, line := rel(id.Pos())
				fmt.Printf("U\t%s\t%d\t%s\t%s\t%d\t%s\t%v\n", name, line, id.Name, tf, tl, kind, called[id])
				return true
			})
		}
	}
	fmt.Fprintln(os.Stderr, "errors", bad)
}
