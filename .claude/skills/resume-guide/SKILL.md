---
name: resume-guide
description: Review or improve a CV/resume or cover letter against the Harvard FAS career centre's guidance. Use when asked to improve, review, proofread or restructure a CV, resume or cover letter.
---

# Resume and cover letter guide

Summarised in our own words from the Harvard FAS Mignone Center for Career Success:
https://careerservices.fas.harvard.edu/resources/create-a-strong-resume/
(read 2026-12-28; open the page for its samples and templates).

## How to use it

1. Read `profile.json`. It is the only source of facts: never add a skill, date, number or duty.
2. Check the document against the lists below and report each failure with the line it is on.
3. Fix what can be fixed from the facts. Ask the candidate for what is missing (numbers, gaps).
4. Rebuild the PDFs and read them back before saying it is done.

## Language

- Specific, factual, plain. Quantify where the profile has a number.
- Active voice; start each bullet with an action verb in the past tense (current work: present).
  Examples: Built, Designed, Tested, Automated, Programmed, Integrated, Validated, Documented,
  Analyzed, Led, Taught, Coordinated, Reduced, Improved.
- Show results, not only duties.
- No "I" or "we", no narrative style, no slang, no flowery wording, no unexplained abbreviations.

## Layout and content

- Tailor to the position. Easy to skim, balanced white space, consistent fonts, dates and emphasis.
- Headings in order of importance; entries newest first. Do not start lines with a date.
- Email and phone present. No references, age or gender, and no photo.
- Explain or close date gaps.
- Check that the PDF kept its formatting; no spelling or grammar errors.

## Cover letter

- One page, to a named person where possible, about this employer and this role.
- Connect experiences to the job's requirements with concrete examples.
- Concise and factual; action words; do not lean on "I"; same font as the CV.

## Using AI on these documents

From the same centre's page, also in our own words:
https://careerservices.fas.harvard.edu/ai-resumes-and-cover-letters/ (read 2026-12-28)

- AI edits and suggests; it is not the primary author, or the result reads generic. Start from the
  candidate's own draft and facts, including impact and numbers, and work bullet by bullet.
- Offer changes as suggestions to weigh. Each line must be accurate and something the candidate can
  speak to in an interview. Read it aloud to catch repetition.
- For applicant tracking systems: basic formatting, skills listed explicitly, and the ad's keywords
  used in context (only where the profile backs them).
- Do not share personal or confidential data with outside AI tools beyond what the task needs.
- Check whether the employer's instructions limit AI use.

Cover letter steps:
1. Pull the three or so most important skills from the full job description.
2. Match each to a real example from the candidate; ask whether they have better ones not on the CV.
3. Read the draft as the recruiter: does it show the candidate can add value? Note strengths and gaps.
4. Keep the candidate's voice, check flow and grammar.

## Local notes

- The user's master CV is what `profile.json` produces without an advertisement (two pages,
  copy in `master_cv/`). A CV for a job uses the same template, leaves out unrelated roles and
  projects, and fits one page.
- Rules on photos and personal details differ by country. These are US conventions; for German
  applications, follow the employer's request and `region` in the app.
- AI is for editing and matching keywords, not for writing the candidate's story for them.
- In this project, job-specific documents are made with `/apply`; layout lives in `ats_latex.py`.
