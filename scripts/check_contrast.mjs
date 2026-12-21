// 计算 Apple 浅色主题文字配色的 WCAG 对比度（要求全部 >= 4.5:1）。
// 用法：node scripts/check_contrast.mjs
const hex = (h) => {
  const s = h.replace("#", "");
  const v = s.length === 3 ? s.split("").map((c) => c + c).join("") : s;
  return [parseInt(v.slice(0, 2), 16), parseInt(v.slice(2, 4), 16), parseInt(v.slice(4, 6), 16)];
};
const blend = (fg, alpha, bg) => fg.map((c, i) => alpha * c + (1 - alpha) * bg[i]);
const lum = (rgb) => {
  const [r, g, b] = rgb.map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const ratio = (a, b) => {
  const l1 = lum(a), l2 = lum(b);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
};

const T = {
  bgGrouped: hex("#f2f2f7"), bgCell: hex("#ffffff"), toolbar: blend([255, 255, 255], 0.88, hex("#f2f2f7")),
  label: hex("#1c1c1e"), label2: hex("#5c5c64"), label3: hex("#6e6e77"),
  accentFill: hex("#0071ec"), accentHover: hex("#0062d6"), accentText: hex("#0062ce"),
  accentTintOnWhite: blend([0, 122, 255], 0.10, hex("#ffffff")),
  accentTintOnGrouped: blend([0, 122, 255], 0.10, hex("#f2f2f7")),
  fill2OnWhite: blend([120, 120, 128], 0.11, hex("#ffffff")),
  fill3OnWhite: blend([120, 120, 128], 0.06, hex("#ffffff")),
  fill3OnCell: blend([120, 120, 128], 0.06, hex("#ffffff")),
  th: hex("#f7f7fa"),
  okText: hex("#116b33"), okBg: hex("#e7f6ec"),
  diffText: hex("#b3261e"), diffBg: hex("#fdecea"), diffTint: hex("#fffafa"),
  pendingText: hex("#5a3bb5"), pendingBg: hex("#f1ecfd"), pendingTint: hex("#faf9ff"),
  suspectText: hex("#8a4b00"), suspectBg: hex("#fdf3e2"), suspectTint: hex("#fffdf7"),
  unmatchedText: hex("#4b5563"), unmatchedBg: hex("#eef0f4"), unmatchedTint: hex("#fafafb"),
  warnText: hex("#7a4a00"), warnBg: hex("#fff6e5"),
  infoText: hex("#0b4a9c"), infoBg: hex("#eaf3ff"),
  srcRuleBg: hex("#e8eef7"), srcRuleFg: hex("#1e4a7a"),
  srcTextBg: hex("#e8eef2"), srcTextFg: hex("#2f5266"),
  srcOcrBg: hex("#fdf1dc"), srcOcrFg: hex("#82500a"),
  srcModelBg: hex("#f0e9fd"), srcModelFg: hex("#5a3bb5"),
  white: hex("#ffffff"), toastBg: hex("#1c1c1e"),
  warnFlagBg: hex("#e0a800"), // not used as text
};

const pairs = [];
const add = (name, fg, bg) => pairs.push({ name, fg, bg });
// 正文/次级文字
add("label on bg-cell", T.label, T.bgCell);
add("label on bg-grouped", T.label, T.bgGrouped);
add("label on toolbar", T.label, T.toolbar);
add("label-2 on bg-cell", T.label2, T.bgCell);
add("label-2 on bg-grouped", T.label2, T.bgGrouped);
add("label-2 on toolbar", T.label2, T.toolbar);
add("label-2 on fill-3 (logbox/code)", T.label2, T.fill3OnCell);
add("label-2 on fill-2 (chip)", T.label2, blend([120, 120, 128], 0.11, T.bgGrouped));
add("label-3 placeholder on white", T.label3, T.bgCell);
add("label on fill-2 button", T.label, T.fill2OnWhite);
add("label on chip x hover", T.label, T.fill2OnWhite);
// 强调色
add("white on accent-fill", T.white, T.accentFill);
add("white on accent-fill-hover", T.white, T.accentHover);
add("accent-text on white", T.accentText, T.bgCell);
add("accent-text on accent-tint/white", T.accentText, T.accentTintOnWhite);
add("accent-text on accent-tint/grouped", T.accentText, T.accentTintOnGrouped);
// 语义状态
add("ok-text on ok-bg", T.okText, T.okBg);
add("ok-text on white", T.okText, T.bgCell);
add("diff-text on diff-bg", T.diffText, T.diffBg);
add("diff-text on diff-tint", T.diffText, T.diffTint);
add("diff-text on white", T.diffText, T.bgCell);
add("pending-text on pending-bg", T.pendingText, T.pendingBg);
add("pending-text on pending-tint", T.pendingText, T.pendingTint);
add("pending-text on white", T.pendingText, T.bgCell);
add("suspect-text on suspect-bg", T.suspectText, T.suspectBg);
add("suspect-text on suspect-tint", T.suspectText, T.suspectTint);
add("suspect-text on white", T.suspectText, T.bgCell);
add("unmatched-text on unmatched-bg", T.unmatchedText, T.unmatchedBg);
add("unmatched-text on unmatched-tint", T.unmatchedText, T.unmatchedTint);
add("unmatched-text on white", T.unmatchedText, T.bgCell);
// 提示
add("warn-text on warn-bg", T.warnText, T.warnBg);
add("info-text on info-bg", T.infoText, T.infoBg);
// 来源标签
add("src-rule", T.srcRuleFg, T.srcRuleBg);
add("src-text", T.srcTextFg, T.srcTextBg);
add("src-mineru", T.srcOcrFg, T.srcOcrBg);
add("src-model", T.srcModelFg, T.srcModelBg);
// 表头 / toast
add("label-2 on th", T.label2, T.th);
add("white on toast", T.white, T.toastBg);

let failed = 0;
for (const p of pairs) {
  const r = ratio(p.fg, p.bg);
  const ok = r >= 4.5;
  if (!ok) failed++;
  console.log(`${ok ? "PASS" : "FAIL"}  ${r.toFixed(2)}:1  ${p.name}`);
}
console.log(`\n${pairs.length - failed}/${pairs.length} pairs >= 4.5:1`);
process.exit(failed ? 1 : 0);
