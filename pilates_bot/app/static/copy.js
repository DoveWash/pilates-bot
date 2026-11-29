// Copy a text box's value. navigator.clipboard is blocked inside Home Assistant's panel iframe
// (no clipboard-write permission), so select the text and use execCommand('copy') first, which
// works there on a button click, and only then try the async clipboard API.
function copyField(id, btn) {
  var el = document.getElementById(id);
  if (!el) return;
  var done = function (ok) {
    btn.textContent = ok ? "Copied" : "Press Ctrl+C";
    setTimeout(function () { btn.textContent = "Copy"; }, 2500);
  };
  el.focus();
  el.select();
  el.setSelectionRange(0, el.value.length);
  var ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  if (ok) return done(true);
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(el.value).then(function () { done(true); }, function () { done(false); });
  } else {
    done(false);  // text is left selected, so Ctrl+C / long-press Copy still works
  }
}
