/**
 * Chromium builds the IME caret rectangle from the layout box of the element
 * that currently has focus. CodeMirror 5 keeps that element -- a hidden
 * textarea -- inside a wrapper that is 3px wide, 0px high and overflow:hidden,
 * with the textarea itself parked at bottom:-1em. The textarea therefore sits
 * entirely outside a box that clips it away, so the caret has no visible
 * rectangle in the layout tree.
 *
 * With an empty caret rectangle Chromium has nothing to report, and the input
 * method falls back to placing its candidate window against the window
 * rectangle -- which on Linux is the bottom edge of the window. Native
 * <input> fields are unaffected, which is why the URL bar follows the cursor
 * while every CodeMirror editor does not.
 *
 * Enlarging the wrapper, letting it overflow, and hiding the textarea with
 * transparent colours keeps CodeMirror's input handling intact while leaving
 * Chromium a real caret box to measure. Only applied on Linux: elsewhere the
 * IME gets its position from the platform and the extra visible box would buy
 * nothing.
 */
const CodeMirror = require('codemirror');

export function fixImeCaretBox(cm) {
  if (!cm || !cm.display || !cm.display.input) return;
  if (typeof navigator !== 'undefined' && !/Linux/i.test(navigator.platform || navigator.userAgent || '')) return;

  const input = cm.display.input;
  const wrapper = input.wrapper;
  const field = typeof input.getField === 'function' ? input.getField() : input.textarea;
  if (!wrapper || !field) return;

  // Out of the document flow: CodeMirror positions this wrapper at the caret
  // via inline top/left on every selection update, so it must not take up
  // space of its own or it would push the editor content down by a line.
  wrapper.style.position = 'absolute';
  wrapper.style.top = '0';
  wrapper.style.left = '0';
  wrapper.style.width = '1em';
  wrapper.style.height = '1em';
  wrapper.style.overflow = 'visible';
  wrapper.style.pointerEvents = 'none';

  // Inside the wrapper and therefore unclipped; invisible, but still laid out.
  field.style.bottom = '0';
  field.style.color = 'transparent';
  field.style.background = 'transparent';
  field.style.caretColor = 'transparent';
}

// Registering as an init hook covers every editor as it is constructed,
// including the ones created outside of the CodeEditor component.
CodeMirror.defineInitHook(fixImeCaretBox);
