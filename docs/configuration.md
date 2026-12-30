# Configuration

Press `e` in AIHawk to change these on the screen. AIHawk reads `aihawk.yaml` in its folder, `~/.aihawk` by default. A missing file, or a missing key, takes the default below. Restart `aihawk` after you edit the file.

Loading a resume rewrites this file, and the rewrite drops the comments you put in it, so keep your notes elsewhere.

## A trial that sends nothing

With the environment variable `AIHAWK_DRY_RUN` set to anything, an application stops once the form is filled and the send control is found: the job is recorded as blocked, with a screenshot, and nothing reaches the employer. Every step the model took on the page is written to `data/trace.log`, with the account password hidden; `AIHAWK_TRACE` set alone writes that file for real applications too. For trying a site or a plugin with a test CV.

## What it costs

AIHawk counts the tokens of every model call and prices them with the gateway's own list, read once per start. The details of each application, on `s`, say what it cost. Jev's calls, which score the jobs, are not counted: they go through another endpoint and cost under a cent per hundred postings.

## The accounts it made

A site that needs a candidate account, such as Workday, gets one made with your email and the `account_password` from your answers. Which sites have one is kept in the `accounts` table of `data/jobs.db`, by host, so the next form on that site signs in instead of registering again. Nothing asks you to sign in by hand.

## Jobright profile keywords

Press `j` in the CSV dashboard to create a Jobright profile. For an existing profile, highlight it and press `e`, then choose **Required job keywords**. Enter one requirement per comma and use `OR` for alternatives. `Python, ("Ruby on Rails" OR "Rails")` requires `Python` and either Rails phrase. Matching ignores case and checks the job description text. Leave the field blank to allow any description.

Jobs that miss a requirement stay in the Jobright feed. A filtered saved list shows jobs with matching description text on file. Older Jobright runs with only a combined summary are omitted while the filter is active.

## Technical skills in tailored resumes

The tailor prioritizes the posting's requirements while carrying forward technical skills from the base resume's Skills section and original experience. A broader base Skills section gets more room within the compact layout. The tailor may add a **Familiarity** row for related tools or practices, with the basis for each new suggestion in `changes.md`. List tools you have used in your base Skills section and describe the associated work if you want a tool credited to a specific role. Strict mode builds Skills from the final experience and skips new Familiarity suggestions.

## Additional experience projects

TailorOffer can build different entries around complementary skills from different employers. To include a project you actually worked on that is missing from your base resume, create an optional file beside the Word resume with the same stem and the suffix `.experience.md`. For `Resume.docx`, use `Resume.experience.md`. Start each project with `## Employer | Existing job title`, using the employer and title written in the base resume. List the project name, your work, actual tools, and any measured outcomes underneath. If your actual title for the alternate work changed, add it on a `Title: …` line. TailorOffer can select the project when it fits the posting. The draft is completed in one run, and `changes.md` records the role plan and any remaining qualification gaps separately from the employer's engineering problems.

In the default tailoring mode, the role plan selects relevant technologies that fit the work, even when the base resume and public pages omit them. TailorOffer attempts to write the selected tools into concrete actions and includes them in the affected project's Technology Stack and in Skills. It checks explicit project exclusions and known date conflicts. `changes.md` records the inferences and calculates remaining technical gaps from the drafted resume. Eligibility criteria such as clearance and citizenship are outside the technical match. Strict mode uses established resume content.

## Your answers

What the forms are told about you beyond the CV (email, phone, location, links, and anything you add) lives in the `answers` table of `data/jobs.db`, the SQLite file in the AIHawk folder. Press `e`, then "Your answers", to see, change or add them; an answer you gave is kept when a new resume is read. `email` and `mail_provider` (gmail or outlook) are the mailbox AIHawk opens for you to sign in to, asked at the start, after the resume, once each time AIHawk opens until a mailbox is connected, and again from "Your mail" in Settings; a site's code can only be read from a mailbox you are signed in to. AIHawk makes an `account_password` the first time it starts and keeps it there: the one password it uses on job sites that need an account, such as Workday, so you can sign in to those sites yourself. It is kept sealed, encrypted with a key in `data/secret.key`, and shown plain under "Your answers". The `answers.yaml` of earlier versions is read once, brought into the table and renamed `answers.yaml.imported`.

| Key | Default | What it does |
|---|---|---|
| `goals` | empty | What you are looking for, in your own words. Jev reads it. |
| `database` | `https://huggingface.co/datasets/feder-cr/jobs/resolve/main/library/manifest.json` | Where the job database is: the URL of its `manifest.json`, or the path of a local one. AIHawk downloads into `data/library` the chunks the search's days need, the newest jobs first; after that, only what changed. |
| `max_age_days` | `15` | How many days back a search looks; "Posted within (days)" in Settings. AIHawk downloads only the part of the database these days need, all of it before the first search. The database holds the last 30 days, so a larger number finds nothing more. A posting its source does not date is dated by the day the database first saw it. |
| `model` | `deepseek/deepseek-v4.1-flash` | Fills the application forms. |
| `quick_model` | `google/gemini-3.5-flash` | Writes the search plan from your CV, and the other short calls of a search. |
| `decision_model` | `typesafe/jev-1.14` | Jev, which answers for each posting whether it is in line with you; how sure it is makes the score, from 1 to 5. |
| `research_model` | `deepseek/deepseek-v4.1-flash` | Summarizes public sources about the target company and the employers and projects in the base resume. |
| `tailor_model` | `deepseek/deepseek-v4.1-flash-1017` | Rewrites the resume, including Skills and any repairs, for each job in aihawk-csv. If the models differ, the app retries with `model` on eligible errors. |
| `filters.include` | empty | Title words to search for. With no `plan`, each word is one title. AIHawk asks for a resume until there is a CV and at least one of these. Reading a resume writes this and `plan`, and the Settings screen does not offer them: a different search comes from a different resume. |
| `filters.exclude` | empty | Whole words: a posting whose title has one of them is left out. |
| `filters.locations` | empty | Places a posting's location must name, as whole words. |
| `filters.countries` | empty | Countries. A posting in one of them passes. With `locations`, a posting that names one of those places passes only if its country is empty or one of these. |
| `filters.cities` | empty | Cities. A posting whose location names one ranks higher; others are not left out. |
| `filters.plan` | empty | The title plan, with `nodes` and `arcs`. Each node has an `id`, a `weight` and `forms`, the wordings with their weights; a node of weight 0 only conditions the arcs. Each arc has `when` or `unless` (a node or a phrase in the title) and `then`, a list of `target` and `multiplier`; the target `*` is the whole title. Empty: the plan is `filters.include`. |
