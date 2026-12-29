// Markdown, and what copying it should put on the clipboard: [Markdown,
// HTML, plain text]. ⟦ and ⟧ mark the selection; without them it is all
// selected. Run in the desktop interface's dev page:
//   (await import("/scripts/copy-cases.js")).run()
// It lists what doesn't match; an empty list is a pass.
import { copyRange } from "/src/gui/copy.ts";
import { htmlToBlocks } from "/src/gui/paste.ts";

export const cases = {
  "plain words take on the look of where they land": ["Just some words.", null, "Just some words."],
  "marks": ["A **bold** and *it* and ***both*** and ~~gone~~ and `x*y`.",
    "A <strong>bold</strong> and <em>it</em> and <em><strong>both</strong></em> and <s>gone</s> and <code>x*y</code>.",
    "A bold and it and both and gone and x*y."],
  "part of a bold phrase": ["A **bo⟦ld phr⟧ase** here", "<strong>ld phr</strong>", "ld phr"],
  "a phrase keeps its spaces": ["One⟦ *two* ⟧three", " <em>two</em> ", " two "],
  "dashes, escapes, entities": ["1990--1995, a pause---here, \\*not\\* AT&amp;T --flag `a--b`",
    "1990&#8211;1995, a pause&#8212;here, *not* AT&amp;T &#8211;flag <code>a--b</code>", "1990–1995, a pause—here, *not* AT&T –flag a--b"],
  "heading and paragraphs": ["# The *Aeneid*\n\nOne line\nand more.\n\nTwo.",
    "<h1>The <em>Aeneid</em></h1>\n<p>One line and more.</p>\n<p>Two.</p>", "The Aeneid\n\nOne line and more.\n\nTwo."],
  "a heading alone, its # left out": ["## ⟦A heading⟧\n\nText", "<h2>A heading</h2>", "A heading"],
  "part of a heading": ["## A ⟦head⟧ing", null, "head"],
  "lists": ["- one\n- two\n    - under **it**\n- three\n\n3. c\n4. d",
    "<ul><li>one</li><li>two<ul><li>under <strong>it</strong></li></ul></li><li>three</li></ul>\n<ol start=\"3\"><li>c</li><li>d</li></ol>",
    "• one\n• two\n    • under it\n• three\n\n3. c\n4. d"],
  "part of a list": ["- one\n- t⟦wo\n- thr⟧ee", "<ul><li>wo</li><li>thr</li></ul>", "• wo\n• thr"],
  "words in one item": ["- one ⟦two⟧\n- three", null, "two"],
  "from a nested item on": ["- a\n    - ⟦b\n- c⟧", "<ul><li>b</li></ul>\n<ul><li>c</li></ul>", "• b\n\n• c"],
  "checklist": ["- [ ] milk\n- [x] bread", "<ul><li>&#9744; milk</li><li>&#9745; bread</li></ul>", "• ☐ milk\n• ☑ bread"],
  "quotation": ["> Arma *virumque*\n> cano\n>\n> Second.", "<blockquote><p>Arma <em>virumque</em> cano</p><p>Second.</p></blockquote>", "Arma virumque cano\n\nSecond."],
  "links": ["See [the **city**](https://a.b/c_d) or <https://a.b> or https://a.b/x or [me](mailto:me@a.b), [file](x.md).",
    "See <a href=\"https://a.b/c_d\">the <strong>city</strong></a> or <a href=\"https://a.b\">https://a.b</a> or <a href=\"https://a.b/x\">https://a.b/x</a> or <a href=\"mailto:me@a.b\">me</a>, file.",
    "See the city (https://a.b/c_d) or https://a.b or https://a.b/x or me (me@a.b), file."],
  "citations and brackets stay": ["So [@smith2020, 4] and [sic] do.", null, "So [@smith2020, 4] and [sic] do."],
  "comments never leave": ["One <!-- secret --> two.\n\n<!-- a\n\nb -->\n\nThree.<!--x-->", "<p>One two.</p>\n<p>Three.</p>", "One two.\n\nThree."],
  "inline footnotes": ["Says **so**^[Smith, *Book*, 4.] and^[Two.] on.",
    "<p>Says <strong>so</strong><sup>1</sup> and<sup>2</sup> on.</p><hr><p><sup>1</sup> Smith, <em>Book</em>, 4.</p><p><sup>2</sup> Two.</p>",
    "Says so¹ and² on.\n\n¹ Smith, Book, 4.\n² Two."],
  "numbered footnotes": ["A.[^b] B.[^a] A.[^b] C.[^none]\n\n[^a]: Note a.\n[^b]: Note *b*\n    runs on.\n\nEnd.",
    "<p>A.<sup>1</sup> B.<sup>2</sup> A.<sup>1</sup> C.[^none]</p>\n<p>End.</p><hr><p><sup>1</sup> Note <em>b</em> runs on.</p><p><sup>2</sup> Note a.</p>",
    "A.¹ B.² A.¹ C.[^none]\n\nEnd.\n\n¹ Note b runs on.\n² Note a."],
  "words inside a footnote": ["Text^[See ⟦*Book*, 4⟧.] on", "<em>Book</em>, 4", "Book, 4"],
  "table": ["| A | B |\n| --- | --: |\n| **x** |  |\n| y | 2 |",
    "<table style=\"border-collapse:collapse\"><tbody><tr><th style=\"border:1px solid #999;padding:4px 8px;text-align:left\">A</th><th style=\"border:1px solid #999;padding:4px 8px;text-align:right\">B</th></tr><tr><td style=\"border:1px solid #999;padding:4px 8px\"><strong>x</strong></td><td style=\"border:1px solid #999;padding:4px 8px;text-align:right\"></td></tr><tr><td style=\"border:1px solid #999;padding:4px 8px\">y</td><td style=\"border:1px solid #999;padding:4px 8px;text-align:right\">2</td></tr></tbody></table>",
    "A\tB\nx\t\ny\t2"],
  "code": ["```js\nlet a = 1 < 2; // <!-- kept -->\n\n  b\n```", "<pre><code>let a = 1 &lt; 2; // &lt;!-- kept --&gt;\n\n  b</code></pre>", "let a = 1 < 2; // <!-- kept -->\n\n  b"],
  "rule, images, breaks": ["One  \ntwo\n\n---\n\n![A map](map.png) ![Web](https://a.b/c.png) ![[x.png]]",
    "<p>One<br>two</p>\n<hr>\n<p>A map <img src=\"https://a.b/c.png\" alt=\"Web\"></p>", "One\ntwo\n\n* * *\n\nA map Web"],
  "details stay behind": ["---\ntitle: X\n---\n\nBody **b**.\n\nTwo.", "<p>Body <strong>b</strong>.</p>\n<p>Two.</p>", "Body b.\n\nTwo."],
  "angle brackets": ["1 < 2 \\<b> & \"q\" **x**", "1 &lt; 2 &lt;b&gt; &amp; &quot;q&quot; <strong>x</strong>", "1 < 2 <b> & \"q\" x"],
};

export function run() {
  const wrong = [];
  for (const [name, [marked, html, text]] of Object.entries(cases)) {
    const from = Math.max(0, marked.indexOf("⟦")), end = marked.indexOf("⟧");
    const doc = marked.replace(/[⟦⟧]/g, "");
    const got = copyRange(doc, from, end < 0 ? doc.length : end - 1);
    const h = got?.html?.replace('<meta charset="utf-8">', "") ?? null;
    if (h !== html) wrong.push({ name, got: h, expected: html });
    if (got?.text !== text) wrong.push({ name: name + " (plain)", got: got?.text, expected: text });
  }
  return wrong;
}

/** What a copy pastes back as, through the HTML other programs see. */
export const roundTrip = (md) => htmlToBlocks(copyRange(md, 0, md.length).html, "")?.map((b) => b.md).join("\n\n");
