// Clipboard HTML as real programs write it, and the Markdown each should
// paste as. Run in the desktop interface's dev page:
//   (await import("/scripts/paste-cases.js")).run()
// It lists what doesn't match; an empty list is a pass.
import { htmlToBlocks } from "/src/gui/paste.ts";

const word = (level, mark, text) =>
  `<p class=MsoListParagraph style='margin-left:.5in;text-indent:-.25in;mso-list:l0 level${level} lfo1'><![if !supportLists]><span style='mso-list:Ignore'>${mark}<span style='font:7.0pt "Times New Roman"'>&nbsp;&nbsp;&nbsp; </span></span><![endif]>${text}<o:p></o:p></p>`;

export const cases = {
  "google doc": [
    `<meta charset='utf-8'><b style="font-weight:normal;" id="docs-internal-guid-1"><h1 dir="ltr"><span style="font-size:20pt;font-weight:400;">The Title</span></h1><p dir="ltr"><span style="font-weight:400;">Plain, </span><span style="font-weight:700;">bold </span><span style="font-weight:400;font-style:italic;">italic</span><span style="font-weight:700;font-style:italic;">both</span><span style="font-weight:400;">.</span></p><br><ul><li dir="ltr" style="list-style-type:disc;"><p dir="ltr"><span>One</span></p></li><ul><li><p><span>Nested</span></p></li></ul><li><p><span>Two</span></p></li></ul></b>`,
    "# The Title\n\nPlain, **bold** *italic**both***.\n\n- One\n    - Nested\n- Two"],
  "word": [
    `<html xmlns:o="urn"><head><style>p{color:red}</style></head><body><!--StartFragment--><h2>Part <b>One</b><o:p></o:p></h2><p class=MsoNormal><b>Split</b><b> bold</b> and\n<i>Mere Christianity</i>,<span style='mso-spacerun:yes'>  </span>1952.<o:p></o:p></p><p class=MsoNormal><o:p>&nbsp;</o:p></p>${word(1, "1.", "First")}${word(2, "a.", "Under")}${word(1, "2.", "Second")}<p class=MsoNormal>After.</p>${word(1, "·", "Dot")}<!--EndFragment--></body></html>`,
    "## Part One\n\n**Split bold** and *Mere Christianity*, 1952.\n\n1. First\n    1. Under\n2. Second\n\nAfter.\n\n- Dot"],
  "word footnotes": [
    `<p class=MsoNormal>Augustine says so.<a style='mso-footnote-id:ftn1' href="#_ftn1" name="_ftnref1" title=""><span class=MsoFootnoteReference>[1]</span></a> Then more.</p><div style='mso-element:footnote-list'><br clear=all><hr align=left size=1 width="33%"><div style='mso-element:footnote' id=ftn1><p class=MsoFootnoteText><a style='mso-footnote-id:ftn1' href="#_ftnref1" name="_ftn1" title=""><span>[1]</span></a> Augustine, <i>City of God</i>, 22.1.</p></div></div>`,
    "Augustine says so.^[Augustine, *City of God*, 22.1.] Then more."],
  "indented quotation, hanging bibliography": [
    `<p>He writes:</p><p style="margin-left:36pt">Late have I loved you.</p><p style="margin-left:36pt">So ancient.</p><p style="margin-left:.5in;text-indent:-.5in">Lewis, C. S. <i>Perelandra</i>.</p>`,
    "He writes:\n\n> Late have I loved you.\n>\n> So ancient.\n\nLewis, C. S. *Perelandra*."],
  "web page": [
    `<h3>History<a href="#h">¶</a></h3><p>See <a href="https://en.wikipedia.org/wiki/Rome_(city)">the <b>city</b></a><sup><a href="https://en.wikipedia.org/wiki/X#cite_note-1">[1]</a></sup> in the 19<sup>th</sup> century, <code>x_y</code>.</p><blockquote><p>Arma virumque<br>cano</p></blockquote><hr><ol start="3"><li>c</li><li>d<p>more</p></li></ol><script>alert(1)</script><p><a href="javascript:alert(1)">no</a> <img src="data:x"><img src="https://a.b/c.png" alt="A [map]"></p>`,
    "### History\n\nSee [the **city**](https://en.wikipedia.org/wiki/Rome_%28city%29) in the 19th century, `x_y`.\n\n> Arma virumque  \n> cano\n\n***\n\n3. c\n4. d\n\n    more\n\nno ![A map](https://a.b/c.png)"],
  "table": [
    `<table><tr><th>Name</th><th>Grade</th></tr><tr><td><p>Eva | E.</p></td><td><b>26</b></td></tr></table>`,
    "| Name      | Grade  |\n| --------- | ------ |\n| Eva \\| E. | **26** |"],
  "checklist": [
    `<ul><li><input type="checkbox" checked> done</li><li><input type="checkbox"> not</li></ul>`,
    "- [x] done\n- [ ] not"],
  "characters Markdown reads": [
    `<p>2 * 3 * 4, snake_case, _x_ and <b>a</b> &lt;b&gt;</p>`,
    "2 \\* 3 \\* 4, snake_case, \\_x\\_ and **a** \\<b>"],
  "underline and color only": [`<span style="text-decoration:underline;color:red">just words</span>`, null],
  "plain paragraphs": [`<p>One.</p><p>Two.</p>`, "One.\n\nTwo."],
  "code editor": [`<div style="font-family:Menlo;white-space: pre;"><div><span style="color:#f00">let</span> x</div></div>`, null],
  "a code block alone": [`<pre><code>x = 1</code></pre>`, null],
};

export function run() {
  const bad = [];
  for (const [name, [html, want]] of Object.entries(cases)) {
    const text = new DOMParser().parseFromString(html, "text/html").body.textContent;
    const got = htmlToBlocks(html, text)?.map((b) => b.md).join("\n\n") ?? null;
    if (got !== want) bad.push({ name, got, want });
  }
  return bad;
}
