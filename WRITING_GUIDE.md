# Writing Guide

Rules for writing and editing a physics paper for a journal. They apply to
both human and agent authors. The goal is a paper that a physicist outside the
subfield reads in one pass and comes away with the main message.

## 1. Before writing

1. **Message first.** State the paper's message in two sentences before
   writing any text. Every section, figure and paragraph must support it.
2. **Figures before text.** Sketch the main figures first, then the captions,
   then the text. A typical set is four to six figures: a concept or setup
   schematic, a simple first result, the main result, and an aggregate result
   such as scaling, error analysis or a comparison with prior work.
3. **Outline.** Fix what is said in which order before drafting. The order is
   hard to change later.
4. **Position the work.** Where a common metric exists, show a plot or table
   that compares this work with published results on that metric.
5. **Word count.** Check the journal's limits for abstract, main text and
   captions. Stay 5 to 10% below them so that revisions do not push the paper
   over.

## 2. Structure

1. **Abstract.** Problem, approach, main result, and why it matters. At most
   two or three numbers, no references, and no term the reader cannot know.
2. **Introduction.** Move from the broad motivation to the specific gap to
   what this paper does, and end with the main result.
3. **Results.** Subheadings state findings. Each subsection supports one key
   result.
4. **Discussion.** Open with the main claim, state the limitations once and
   plainly, and end with a concrete outlook. The abstract, introduction and
   discussion must each add something rather than repeat each other.
5. **Methods, appendices and supplement.** Hold the protocol details,
   hyperparameters, derivations and secondary checks. Keep them as short as
   completeness allows.
6. **Cover fully or briefly.** A topic is either treated with enough detail to
   stand on its own or mentioned in one sentence. Half-finished side topics
   invite referee debates and lengthen the paper. Cut them or move them to the
   supplement.

## 3. Paragraphs and order of discussion

1. **Topic sentences.** Every paragraph opens with a sentence that says what
   the paragraph shows. Reading only first sentences should give the argument.
2. **Order within a result.** Discuss (i) what was done, (ii) what was
   observed, including what seems obvious, (iii) why the observation makes
   sense, starting with the main features, (iv) what it means, and only then
   (v) where it deviates from expectation and why. Do not lead with
   discrepancies.
3. **Introduce things in one place.** When introducing a system, model or
   method, give all its relevant parameters and symbols at once. Spreading
   them over the paper costs space and repeats sentences.
4. **One aspect at a time.** Finish discussing an aspect before moving to the
   next.

## 4. Sentences and words

1. **One statement per sentence**, as short as the statement allows. Vary
   sentence length.
2. **Active voice and present tense** where natural.
3. **Be precise and quantitative.** Do not write "small", "fast" or "large"
   without a reference value.
4. **Avoid ambiguous pronouns.** Repeat the noun instead of an unclear "this"
   or "it".
5. **No lab lingo or working names.** Use standard terms. Remove internal
   names of runs, seeds, scripts and files.
6. **Define every symbol and acronym at first use**, and give a variable's
   value when introducing it, for example "L = 8 sites".
7. **Numbers.** Use two or three significant figures in the text. Each
   paragraph carries only the numbers needed for its claim. Put the rest in
   tables, figures or the supplement.
8. **Simple words.** Use "use", "show", "fix", not "utilize", "demonstrate",
   "rectify". Avoid filler such as "it is worth noting", "importantly",
   "notably" and "in order to", and avoid buzzwords and clichés.
9. **Punctuation.** No em dashes. Use semicolons sparingly.

## 5. Figures

1. **One message per figure**, which could be summarized as a short title.
   Do not mix categories, such as setup sketches and data, unless the figure
   is the concept figure.
2. **Size.** Fit one-column or two-column width. Information flows from left
   to right and top to bottom. The figure stays readable in grayscale and in
   print.
3. **Axes.** Label as "Name, symbol (unit)", for example
   "Relative energy error, ΔE/|E|" or "Time, t (µs)". No offset
   exponents such as "1e-6" on the axis. Tick marks point inward, and tick
   labels stay within the plot area.
4. **Fonts.** One sans-serif font. Axis labels at the caption font size, tick
   labels one point smaller, nothing below the journal's minimum.
5. **Clutter.** Use gridlines only to mark a meaningful value such as a
   threshold or an exact result. Align subpanels by their frames.
6. **Format.** Vector graphics for plots and schematics; raster only for
   images such as micrographs or camera frames.
7. **Notation.** Italic for variables, roman for labels and names, consistent
   with the text.
8. **Colors and symbols.** Keep the same color and symbol for the same
   quantity across all figures.

## 6. Captions and references to figures

1. **Captions say what is shown:** what is plotted against what, and which
   symbol, line or color means what. Reuse the axis-label wording. Keep them
   short, typically 60 to 100 words.
2. **No physics in captions.** Interpretation, discussion and discrepancies
   belong in the main text.
3. **Describe, then cite.** The text first states what the reader should see
   and what it means, then refers to the figure: "The energy error decreases
   exponentially with the number of features and saturates at the noise
   floor, see Fig. 3(a)." Never start a sentence with "Figure 3(a) shows".
   "The setup is shown in Fig. 1" is not a description.
4. **Explain every figure in the text.** Do not assume anything is obvious.
   A figure that does not need explaining in the main text belongs in the
   supplement or nowhere.
5. **Placement.** Place each figure after its first mention, preferably at the
   top of a column, and check the compiled PDF.

## 7. LaTeX

1. Use non-breaking spaces between numbers and units and before references
   (`10~ns`, `Fig.~2`).
2. Use proper quotes (` ``text'' `) and the `siunitx` package or consistent
   manual formatting for units.
3. Use the journal's bibliography style. Cite published versions instead of
   arXiv preprints where they exist.
4. Before submission, remove comments from the source and check that no
   reference or citation shows as "??".

## 8. Revising

1. **Revisions should not lengthen the paper.** For every addition, look for
   something to cut.
2. **Address every referee comment in the manuscript**, not only in the reply
   letter. The referee speaks for future readers.
3. **Provide a diff** with each revised version and list any comment not
   addressed, with the reason.
