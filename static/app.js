// 页面轻量交互：全选勾选、把台账/横幅中的提交号填入撤销框。
(function () {
  "use strict";

  var selectAll = document.getElementById("select-all");
  var checks = document.querySelectorAll(".order-check");
  if (selectAll && checks.length) {
    selectAll.addEventListener("change", function () {
      checks.forEach(function (cb) { cb.checked = selectAll.checked; });
    });
    checks.forEach(function (cb) {
      cb.addEventListener("change", function () {
        selectAll.checked = Array.prototype.every.call(checks, function (c) { return c.checked; });
        selectAll.indeterminate = !selectAll.checked &&
          Array.prototype.some.call(checks, function (c) { return c.checked; });
      });
    });
  }

  var undoInput = document.getElementById("undo-commit-input");
  document.querySelectorAll(".fill-commit[data-commit]").forEach(function (el) {
    el.addEventListener("click", function (ev) {
      ev.preventDefault();
      if (!undoInput) { return; }
      undoInput.value = el.getAttribute("data-commit");
      var section = document.getElementById("undo");
      if (section) { section.scrollIntoView({ behavior: "smooth", block: "start" }); }
      undoInput.focus();
    });
  });
})();
