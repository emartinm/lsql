// CodeMirror 6 editor for SQL and PL/SQL, bundled by build.sh into a single static file
// that exposes window.SqlEditor:
//
//   const view = SqlEditor.create(element, {doc: "...", readOnly: false});
//   SqlEditor.getCode(view) / setCode(view, text) / setReadOnly(view, bool)
//   SqlEditor.showError(view, [line, col], message) / clearErrors(view)
//   SqlEditor.highlight(element)  // colors the <pre><code> blocks inside element, which contain SQL
//
// Lines and columns start in 0, as the judge reports them.

import { basicSetup, EditorView } from "codemirror";
import { indentWithTab } from "@codemirror/commands";
import { PLSQL } from "@codemirror/lang-sql";
import { defaultHighlightStyle, indentUnit } from "@codemirror/language";
import { lintGutter, setDiagnostics } from "@codemirror/lint";
import { Compartment, EditorState } from "@codemirror/state";
import { keymap } from "@codemirror/view";
import { highlightCode } from "@lezer/highlight";
import { StyleModule } from "style-mod";

const editable = new Compartment();

function editability(readOnly) {
  return [EditorState.readOnly.of(readOnly), EditorView.editable.of(!readOnly)];
}

export function create(parent, { doc = "", readOnly = false } = {}) {
  return new EditorView({
    parent,
    state: EditorState.create({
      doc,
      extensions: [
        basicSetup,
        keymap.of([indentWithTab]),
        indentUnit.of("    "),
        PLSQL.language, // Only the language: sql({dialect: PLSQL}) would also autocomplete keywords
        lintGutter(),
        editable.of(editability(readOnly)),
      ],
    }),
  });
}

export function getCode(view) {
  return view.state.doc.toString();
}

export function setCode(view, text) {
  view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: text } });
}

export function setReadOnly(view, readOnly) {
  view.dispatch({ effects: editable.reconfigure(editability(readOnly)) });
}

// Marks the word (or the single character) in the given position
export function showError(view, [row, col], message) {
  const doc = view.state.doc;
  const line = doc.line(Math.min(Math.max(row + 1, 1), doc.lines));
  const from = Math.min(line.from + Math.max(col, 0), line.to);
  const word = /^[\p{L}\p{N}_$#]+/u.exec(doc.sliceString(from, line.to));
  const to = Math.min(from + (word ? word[0].length : 1), line.to);
  view.dispatch(setDiagnostics(view.state, [{ from, to, severity: "error", message }]));
}

export function clearErrors(view) {
  view.dispatch(setDiagnostics(view.state, []));
}

// Colors the SQL code of the <pre><code> blocks inside root like the editor. Can be called again
// when new blocks are added
export function highlight(root = document) {
  StyleModule.mount(document, defaultHighlightStyle.module);
  for (const block of root.querySelectorAll("pre > code:not(.sql-code)")) {
    const code = block.textContent;
    const colored = document.createDocumentFragment();
    highlightCode(
      code,
      PLSQL.language.parser.parse(code),
      defaultHighlightStyle,
      (text, classes) => {
        const span = document.createElement("span");
        span.className = classes;
        span.textContent = text;
        colored.append(classes ? span : text);
      },
      () => colored.append("\n"),
    );
    block.replaceChildren(colored);
    block.classList.add("sql-code");
  }
}
