/* Text that does not fit its box gets smaller (down to 60%), so a long product name is never cut in half. */
window.pdFitLabels = function (root) {
  root.querySelectorAll(".lbl-p[data-size]").forEach(function (el) {
    var full = +el.dataset.size, size = full;
    el.style.fontSize = full + "pt";
    while (size > full * .6 && (el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1)) { size -= .25; el.style.fontSize = size + "pt"; }
  });
};
