---
name: Flowforge
description: A live view of approval requests, drawn as a multi-part carbonless form.
colors:
  ink: "oklch(0.27 0.075 264)"
  ink-soft: "oklch(0.47 0.055 264)"
  carbon: "oklch(0.29 0.105 264)"
  carbon-high: "oklch(0.38 0.115 264)"
  on-carbon: "oklch(0.97 0.012 264)"
  on-carbon-soft: "oklch(0.83 0.045 264)"
  print: "oklch(0.5 0.15 262)"
  rule: "oklch(0.87 0.028 262)"
  rule-strong: "oklch(0.6 0.075 262)"
  desk: "oklch(0.955 0.014 262)"
  sheet: "oklch(1 0 0)"
  refusal: "oklch(0.51 0.19 27)"
  ply-0: "oklch(0.86 0.075 232)"
  ply-1: "oklch(0.855 0.085 355)"
  ply-2: "oklch(0.93 0.135 100)"
  ply-3: "oklch(0.875 0.1 148)"
typography:
  title:
    fontFamily: "Helvetica Neue, Helvetica, Arial, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 700
    lineHeight: 1.25
    letterSpacing: "-0.015em"
  head:
    fontFamily: "Helvetica Neue, Helvetica, Arial, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    fontSize: "1rem"
    fontWeight: 700
    lineHeight: 1.45
  body:
    fontFamily: "Helvetica Neue, Helvetica, Arial, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.45
  control:
    fontFamily: "Helvetica Neue, Helvetica, Arial, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 500
    lineHeight: 1.45
  small:
    fontFamily: "Helvetica Neue, Helvetica, Arial, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 400
    lineHeight: 1.45
  slip:
    fontFamily: "Helvetica Neue, Helvetica, Arial, PingFang SC, Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    fontSize: "0.6875rem"
    fontWeight: 700
    lineHeight: 1.35
  code:
    fontFamily: "ui-monospace, SF Mono, Menlo, monospace"
    fontSize: "0.75rem"
    lineHeight: 1.4
rounded:
  slip: "2px"
  paper: "3px"
  control: "4px"
  switch: "10px"
  round: "50%"
spacing:
  tight: "6px"
  sm: "8px"
  md: "10px"
  gutter-phone: "16px"
  gutter-half: "20px"
  gutter: "24px"
components:
  button-primary:
    backgroundColor: "{colors.print}"
    textColor: "{colors.sheet}"
    rounded: "{rounded.control}"
    padding: "6px 14px"
  button-primary-hover:
    backgroundColor: "{colors.carbon-high}"
  button-primary-active:
    backgroundColor: "{colors.carbon}"
  nav-link:
    textColor: "{colors.on-carbon}"
    rounded: "{rounded.control}"
    padding: "7px 26px 8px 8px"
  nav-link-current:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
  version-link:
    textColor: "{colors.ink-soft}"
    rounded: "{rounded.paper}"
    padding: "4px 10px"
  version-link-hover:
    backgroundColor: "{colors.rule}"
    textColor: "{colors.ink}"
  version-link-current:
    backgroundColor: "{colors.carbon}"
    textColor: "{colors.on-carbon}"
  chip:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
    typography: "{typography.control}"
    rounded: "{rounded.paper}"
    padding: "3px 9px"
  form-field:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
    padding: "5px 12px 7px"
  task:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "9px 11px 5px"
    width: "160px"
    height: "76px"
  task-passed:
    backgroundColor: "{colors.desk}"
  slip:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
    typography: "{typography.slip}"
    rounded: "{rounded.slip}"
    padding: "1px 7px 2px"
  countersign-tag:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
    rounded: "{rounded.slip}"
    padding: "0 6px 1px"
  transfer-tag:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.ink}"
    rounded: "{rounded.slip}"
    padding: "0 6px 1px"
  refusal-tag:
    backgroundColor: "{colors.refusal}"
    textColor: "{colors.sheet}"
    typography: "{typography.slip}"
    rounded: "{rounded.slip}"
    padding: "2px 7px"
  notice:
    backgroundColor: "{colors.sheet}"
    textColor: "{colors.refusal}"
    rounded: "{rounded.paper}"
    padding: "5px 10px 6px"
  badge:
    textColor: "{colors.ink}"
    rounded: "{rounded.paper}"
    size: "28px"
---

# Design System: Flowforge

## Overview

**Creative North Star: "The Carbonless Form"**

The interface looks like a multi-part office form. A carbon-blue rail sits beside a pale blue desk, a white sheet carries the process diagram in blue printing ink, and each department has its own coloured ply. A request is a slip of paper that moves across the sheet and takes the colour of the department that holds it.

The system is dense, flat and quiet, so that a change stands out. Almost everything is blue on white or pale blue. The bright colours carry information: a ply says which department, and red says that something was refused, is wrong or is disconnected.

**Key Characteristics:**
- One process diagram owns the screen. Everything else supports it.
- Blue structure, four reserved ply colours, one reserved red.
- Ruled lines and thin borders instead of floating cards.
- Compact Helvetica text with tabular numerals.
- One choreographed motion: the slip travelling along its route.

## Colors

Blue ink on white paper, with four pale paper colours and one red that all have fixed meanings.

### Primary
- **Printing Blue** (`print`): Links, buttons, the checked switch, form field borders and labels, focus outlines, and the outline of steps the request has not reached.
- **Carbon Blue** (`carbon`): The rail, the current version link and pressed buttons.
- **Raised Carbon** (`carbon-high`): Hovered buttons, text selection, the select box in the narrow rail and the line above the rail's foot.

### Tertiary
The four plies follow the order of the list of departments.
- **Blue Ply** (`ply-0`): The first department.
- **Pink Ply** (`ply-1`): The second department.
- **Canary Ply** (`ply-2`): The third department. Also a layer of the logo.
- **Green Ply** (`ply-3`): The fourth department. Also a layer of the logo.
- **Refusal Red** (`refusal`): Refused calls, problems in a draft and a lost connection.

### Neutral
- **Ink** (`ink`): Main text, the route a request has taken, and borders of the steps it passed or waits at.
- **Soft Ink** (`ink-soft`): Secondary text, table heads, times and step names below events and gateways.
- **On Carbon** (`on-carbon`): Main text on the rail.
- **Soft On Carbon** (`on-carbon-soft`): Group headings and secondary text on the rail.
- **Rule** (`rule`): Dividers between regions, table rows and activity entries.
- **Strong Rule** (`rule-strong`): Diagram lines that have not been taken, and scrollbars.
- **Desk** (`desk`): The page background, and the fill of passed steps.
- **Sheet** (`sheet`): The diagram surface, form fields, the current rail link, and the fill used when no single department applies.

### Named Rules
**The Ply Rule.** The four ply colours belong to departments and the logo. Never use one for decoration, status or emphasis. Keep a department name or the legend in view wherever a ply appears.

**The Red Means Refused Rule.** Red is only for refusals, problems and a lost connection. Always pair it with words, and with the refusal icon where it marks a refused call or a problem in a list. A rejection is a decision and not a refused call, so it is drawn in ink with a cross.

**The Mixed Holder Rule.** When the people who can act are in several departments, or the department has no ply, use Sheet instead of picking a colour.

## Typography

**Display Font:** Helvetica Neue (with Helvetica, Arial, then PingFang SC, Microsoft YaHei and Noto Sans CJK SC for Chinese)
**Body Font:** The same stack
**Label/Mono Font:** ui-monospace (with SF Mono, Menlo)

**Character:** One plain sans family does all the work, as on a printed office form. Weight and size separate the levels. Monospace marks tool names and error codes.

### Hierarchy
- **Title** (700, 1.5rem, 1.25): The request number or process name. Letter spacing is -0.015em.
- **Head** (700, 1rem, 1.45): Headings of the sections below the diagram.
- **Body** (400, 0.875rem, 1.45): Sentences, tables, activity and links. Weight 500 marks field values, row headings and rail links, and 700 marks people in the activity list. The text of the empty state stays within 68ch.
- **Control** (500, 0.8125rem, 1.45): Status chips and the language button. Task names use the same size at 700, with a line height of 1.25.
- **Small** (400, 0.75rem, 1.45): Table heads, times, the legend, diagram labels and secondary rail text. Rail group headings use weight 500.
- **Slip** (700, 0.6875rem, 1.35): Slips and refusal tags. Badge initials share the size and weight. Form field labels, countersign tags and transfer tags share the size at 400.
- **Code** (400, 0.75rem, 1.4): Tool names and error codes.

### Named Rules
**The Tabular Rule.** Numerals are tabular everywhere, so amounts, times and request numbers line up.

**The Data Stays As Written Rule.** Names, form values and comments are data and are never translated. Interface words exist in Chinese, the default, and English, and both must fit every component.

## Layout

The page fills the window. A 232px rail switches between three views and lists processes and requests. The list of calls and the load are one scrolling column each. On the workflow view, the rest is a stack of three: a title area, the diagram across the full width, and a deck of two equal columns with details on the left and activity on the right. Each deck column scrolls on its own. With no process yet, the deck shows only activity, in one column.

Side gutters are 24px, then 20px from 960px down and 16px from 700px down. Table rows have 8px and activity rows 9px of padding above and below. Small gaps are mostly 6px, 8px or 10px.

- **Half a desktop screen (960px and below):** The rail becomes a sticky top bar and its lists become a select box. The page scrolls as one.
- **Phone (700px and below):** The deck becomes one column, details first. Table cells move closer together, so that comments fit. The switch and notice move above the title. The logo loses its name, and the view links take a row of their own in the bar. The stages of a call run from top to bottom. The select box, view links, language button, switch and checkbox row are at least 44px high.

The diagram fits itself to the canvas. It runs left to right when there is room and grows up to 1.3x, limited by both width and height. When it does not fit, it runs top to bottom at its normal size. If the vertical form would be too wide as well, it stays horizontal and the canvas scrolls. Above 960px the canvas is between `clamp(236px, 37dvh, 340px)` and 56dvh high. Below that it grows with its content.

## Elevation & Depth

The system is flat. Regions are separated by tone (carbon, desk, sheet) and by 1px rules. Only a step that waits for someone, and a slip in motion, cast a shadow. The inner lines of the form field strip are drawn with `box-shadow`, but they are printed rules and not depth.

### Shadow Vocabulary
- **Waiting step** (`box-shadow: 0 6px 14px -6px oklch(0.27 0.075 264 / 0.45)`): The task that has to be acted on now.
- **Slip in motion** (`box-shadow: 0 5px 10px -3px oklch(0.27 0.075 264 / 0.5)`): The slip while it travels. It lies flat again when it arrives.

### Named Rules
**The Lifted Paper Rule.** A shadow means "this is active now". Containers at rest never have one.

## Shapes

Corners are small, like cut paper. Slips, refusal tags, countersign tags, transfer tags and swatches use 2px. Chips, form fields, notices, badges and version links use 3px. Buttons, rail links, the select box and tasks use 4px. Only the switch is a pill (10px), and only dots, the switch knob and events are circles.

Printed borders are thin: 1px for form fields, chips and notices, and 1.5px for diagram steps. In the diagram, tasks are rectangles, gateways are squares turned by 45 degrees, and events are circles. An end event has a 4px ring. Lines bend with an 8px radius.

Icons are 14px line drawings on a 16-unit grid, with a 1.5 stroke, round caps and the current text colour. They are 16px in gateways and 11px in refusal and transfer tags.

## Components

### Buttons
Plain and solid.
- **Shape:** Gently rounded (4px), at least 34px high.
- **Primary:** White text at weight 500 on Printing Blue, with 6px 14px of padding.
- **Hover / Active:** Raised Carbon, then Carbon Blue, over 150ms.
- **On the rail:** The language button is transparent with On Carbon text. Hover adds white at 10%.
- **Focus:** A 2px Printing Blue outline with a 2px offset, on every focusable element. The rail's links, select box and language button use white instead.

### Chips
Stamped status labels beside the title.
- **Style:** 1px Ink border, 3px corners, weight 500. The fill is the ply of the department that holds the request.
- **State:** One chip per waiting step. A completed request gets one white chip with a check icon. A returned request gets one chip with a return arrow and the applicant's name, on the ply of the applicant's department.
- **Round:** From the second round on, a white chip with the round follows.

### Rejection Note
Two lines below the title while a request is returned. The first says who rejected it, at which step, and that it waits for the applicant. The second is the comment. Ink text, at most 80ch, without a box or an icon.

### Form Field Strip
The request's data as a row of printed boxes.
- **Style:** White, with a 1px Printing Blue outline and matching inner lines.
- **Content:** A small Printing Blue label above the value at weight 500. Boxes wrap, and the strip scrolls beyond 124px.
- It shows data and is not an input.

### Switch and Select
- **Switch:** A 36px by 20px pill with a 12px knob. Off is a Soft Ink outline on white. On is Printing Blue with a white knob.
- **Select:** Only in the narrow rail. Raised Carbon fill with a 1px Soft On Carbon border and 4px corners.

### Navigation
- **Rail links:** Two lines, a name and a smaller second line. Both are cut with an ellipsis.
- **Hover / Active:** White at 8%, then 14%.
- **Current:** A white sheet with Ink text.
- **Changed:** An 8px white dot stays until the item is opened.
- **Requests:** The second line shows a swatch for each step that is waiting, and names the departments.
- **View links:** Three links under the logo, Workflow, Calls and Load. The current one is a white sheet, like the current rail link.
- **Version links:** Small links under the process name. The current one is filled with Carbon Blue.

### Tables and Activity
- **Style:** No containers. Rows are separated by 1px rules.
- **Decision:** An icon and a word. A check is approved, a person is waiting, a cross is rejected and a dash is cancelled. The cancelled one is Soft Ink.
- **Rounds:** From the second round on, a small Soft Ink heading separates the rounds of the approvals table. The round in which the request last started again from the beginning says so, and that earlier approvals no longer count.
- **Countersign line:** A sentence above the approvals table for each countersign step that is open: who has approved, and who is still awaited.
- **Reminder line:** A sentence above the approvals table: how many reminders the applicant sent, and to whom and when the last one went. It gives the day as well unless that is today.
- **Transfer row:** A sentence across the table, below the task and without a rule between them: who transferred it to whom, with the note in quotes. The receiver is at 700. A later round does not repeat the transfers of an earlier one.
- **Swatch:** A 12px square with a thin translucent Ink border, before a person or department.
- **Activity entry:** A 28px badge with the person's initials on their ply, a sentence, the tool name in monospace, and the time. A refused call turns the tool line red and adds the refusal icon. A resubmission lists every field that changed, with the old value, an arrow and the new value at 700, and says when all approvals started again. A repeated start and a dry run have a second line that says nothing was created, and they leave no changed dot in the rail.

### Calls
The second view: one row for each call, separated by 1px rules, newest first. A new row fades from Rule like a new step.
- **Row:** Kind, name in monospace, caller, outcome, total time, size and time of day. The outcome is an icon and a word. A refused or failed call has its name and outcome in red, with the refusal icon. The row opens and closes in place, by mouse or keyboard.
- **Stage:** A box with a 4px corner, a name, a time, a bar and a conclusion in words. The boxes stand in a row, joined by a line. All bars of a call share one scale, and a full bar is the whole call.
- **Passed:** White with an Ink border and a check.
- **Stopped:** A 2px border. It is red with the refusal icon for a refused or failed call. It is Ink for a call that asked for a confirmation, with a person, or did not get it, with a dash.
- **Not needed and not reached:** A dashed Strong Rule border, Soft Ink text and the words. No bar.
- **Fingerprints:** Two printed boxes side by side, then a check and a sentence when they match, or the refusal icon and a red sentence when they differ.
- **Before the stages were measured:** A sentence, and no boxes.

### Load
The third view: how much is stored, the last minute, and the measured load tests. Its drawings are SVG in Printing Blue with Rule for lines, and their text is HTML beside them, so it keeps its size at every width. They are drawn again once a second, without motion.
- **Nameplate:** A form field strip with the database, the requests and the audit rows. The values have the size of a Title, and of a Head on a phone.
- **Calls per second:** One bar for each second, on a scale that ends with a round number. The average is a figure at Title size above it. The sentence below gives the total, or the second under the pointer. A second that was not read has no bar, and a sentence says so.
- **Refused calls:** Two figures with their error codes. They are Ink and not red, because a count of zero is the good news here.
- **Time per tool:** A table. A Printing Blue dot is the median, an Ink tick is the p99, and the table heads show both marks. All tools share one scale. On a phone, the drawing goes below the numbers.
- **Load tests:** Four measures with one bar for each run, always in the same order. The value stands above its bar. A run that nobody has measured has a dashed Strong Rule box and says so. A table names the date, the machine, the data and the report of each run.
- **Several servers:** Three measures, each with a pair of bars for 1, 4 and 8 servers. SQLite is Strong Rule and PostgreSQL Printing Blue, always in this order and with their names. The bar is the median, and an Ink line across it is the range. `BUSY` has numbers and no bars, because a tenth of a percent would fill one. The finding stands above in one sentence at 700, and the unequal terms below.
- **Races:** One column for each race, with the number that succeeded as a figure at Title size. Below it are the calls that came too late and those that found the database busy.

### Inside the Engine
Two index tabs stand on the top edge of the diagram: how it stands, and how the engine came to it. The current tab is Sheet with a Rule border and joins the sheet below. The second one replaces the deck and adds a strip.
- **Strip:** White, below the diagram: previous, play and next as primary buttons, a slider in Printing Blue, and the place in words at 700. A sentence below says what the step or path is. A path with a defect has it in red with the refusal icon. A disabled button is Soft Ink on Rule.
- **Badge:** A white chip after the title with a check: the replay agrees with the database, or all checks passed. When that is not so, it is red with the refusal icon.
- **Lists:** The steps or paths on the right, one row each. The current one is filled with Carbon Blue, like a version link. Rounds have the headings of the approvals table.
- **What happened:** Four ruled rows: before, what somebody did, what the engine then did, after.
- **Words:** A token is a copy of the request, and its engine name (K1, K2) is data in monospace. A path is walked by a test slip.
- **Playing:** The slip travels when a step or path was chosen, or on play and next. The slider and previous draw the final state at once.

### Notice
The newest call, shown at the top right for as long as it is a refused one. White, with a 1px red border, red text and the refusal icon.

### Process Diagram
The signature component. The request's route lies over the process.
- **Task:** 160px by 76px, with a name and one line for who acts, each up to two lines long.
- **Not reached:** White with a Printing Blue border. Lines are Strong Rule at 1.5px.
- **Passed:** Desk fill with an Ink border. The route is Ink at 2.5px.
- **Waiting:** The department's ply, a 2px Ink border and the waiting shadow.
- **Rejected:** White with a 2px Ink border and no shadow. A cross and the name of the person who rejected it.
- **Cancelled:** White with a Strong Rule border, a Soft Ink name, a dash and the word. A resubmission makes it wait again.
- **Countersign:** A white tag on the lower edge says that everyone must approve. Once somebody has approved, the step has one line with a check for those who have and one line for the rest. Each line is a name, or a count for several people, and the step name is then cut to one line.
- **Draft:** Dashed task borders and dashed lines.
- **Problem:** The step or line turns red. A label on it turns bold.
- **Path before it started again:** Round Soft Ink dots at 3.5px, only step by step and with a line sample in the legend. The path since then is Ink.
- **A path that gets stuck:** The join and the lines on which nothing arrives are red.
- **Transferred:** A white tag on the lower edge with who handed the step over, an arrow and who received it. The note is on a second line, cut with an ellipsis at 128px. When several tasks of the step were transferred, the tag only counts them. It stays after the approval.
- **Refused:** A red tag on the lower edge of the step names the person.
- **Tags:** They stack below the step with 2px between them, in the order countersign, transfer, refusal. The diagram moves its steps apart when a stack would reach the next one.
- **Legend:** Every diagram has one below it, with all departments and their plies.

### Slip
A small tag with the request number. It rests on the top edge of a waiting step in that department's ply, with the department name after the number. It is white when no single department holds the request. At a join it says how many branches have arrived. While a request is returned, its slips stay at the steps they had reached and take the ply of the applicant's department.

The slip travels along the flows that the server recorded, 520ms per flow with `cubic-bezier(.45, 0, .15, 1)`, and the Ink route is drawn behind it. It separates into copies at a fork and becomes one again at the join. The colour changes on arrival. Under reduced motion or in a hidden tab the travel is skipped and the final state is drawn at once.

This is the only choreographed motion. State changes use short transitions of 150ms to 250ms, and a new or changed step fades from Rule over 1400ms. Reduced motion turns these off too.

### Sign-in Page
A page of its own at `/sign-in`. It uses the same paper and ink, without a script or any file of the live page.
- **Frame:** A Carbon Blue bar with the logo and the language link, then one column of at most 480px on Desk. No card and no shadow.
- **Who asks:** The form field strip as two printed boxes, one below the other: the client, and the address it returns to. Both are data and are shown as written.
- **Inputs:** White, with a 1px Printing Blue outline, 3px corners and a small Printing Blue label above. They are at least 40px high, 44px on a phone, and their text is 1rem.
- **Allow and Deny:** Allow is the primary button and comes first. Deny is the only second button in the system: Printing Blue text and outline without a fill, and Rule on hover.
- **Refused:** The notice, above the inputs.

## Do's and Don'ts

### Do:
- **Do** let the diagram take the full width and keep supporting detail below it.
- **Do** use a ply only to show which department holds or acts, with a name or the legend in view.
- **Do** put Ink text on every ply.
- **Do** make a refusal as visible as a success: in the notice, on the step and in the activity list.
- **Do** separate content with 1px rules and tone.
- **Do** put new interface words in `words.js` in both languages, and those of the sign-in page in `signin/words.py`.
- **Do** draw the final state directly when motion is reduced or the tab is hidden.

### Don't:
- **Don't** use red for emphasis, for decoration or for a step that is only waiting.
- **Don't** give a ply colour to a status, a button or a chart.
- **Don't** put shadows on containers at rest.
- **Don't** translate names, form values or comments.
- **Don't** add another choreographed motion that competes with the slip.
- **Don't** shrink the diagram to make it fit. Turn it, then let it scroll.
