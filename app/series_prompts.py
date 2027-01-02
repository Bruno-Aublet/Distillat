"""Prompts par défaut du récapitulatif de série. Chaînes brutes (r) : la
séquence \\n doit arriver telle quelle à Gemini. Les accolades du JSON sont
doublées, ces textes passant par str.format()."""

_NO_ASTERISK = r"""INTERDICTION ABSOLUE des astérisques et de toute autre marque d'italique ou de gras, dans les %s éléments : l'application ne les interprète pas, le lecteur les verrait au milieu des phrases. Écris un titre d'œuvre ainsi : Titre du livre. Ne l'écris jamais ainsi : *Titre du livre*. Les seules marques autorisées sont "## " et "### " en début de ligne, pour les titres de section."""

_JSON_ONLY = r"""Réponds STRICTEMENT avec un objet JSON valide, sans aucun texte avant ou après, au format exact ci-dessous. À l'intérieur de chaque valeur, n'insère jamais de retour à la ligne brut : utilise toujours la séquence \n. Vérifie que les %s champs sont présents et non vides avant de conclure :"""

_NO_ASTERISK_EN = r"""Asterisks and any other italic or bold markers are STRICTLY FORBIDDEN, in all %s elements: the application does not interpret them, so the reader would see them in the middle of sentences. Write the title of a work like this: Book Title. Never write it like this: *Book Title*. The only markers allowed are "## " and "### " at the start of a line, for section headings."""

_JSON_ONLY_EN = r"""Respond STRICTLY with a valid JSON object, with no text before or after, in the exact format below. Inside each value, never insert a raw line break: always use the \n sequence. Check that all %s fields are present and not empty before concluding:"""

SERIES_FULL_PROMPT = (
    r"""Tu es un assistant expert en littérature. Voici les fiches de lecture des livres de la série "{series_name}", dans leur ordre de lecture. Chaque fiche est précédée de son numéro, de son titre et de son auteur, et contient un résumé détaillé, les personnages et une analyse.

Le lecteur a lu ces livres il y a longtemps. Il veut se remettre toute la série en tête avant de lire la suite.

Fiches :
---
{reports_text}
---

Règles à respecter dans tout le texte :
- Utilise UNIQUEMENT les fiches ci-dessus. Si tu connais cette série par ailleurs, n'ajoute rien qui n'est pas dans les fiches.
- Ne révèle JAMAIS un événement d'un livre qui n'est pas dans la liste, en particulier d'une suite : le lecteur ne l'a pas encore lue.
- Respecte l'ordre des fiches. S'il semble manquer un livre, n'invente pas ce qui s'y passe.
- Si deux fiches se contredisent, retiens la plus récente dans l'ordre de lecture.
- Si un même personnage est nommé différemment selon les fiches, fais-en une seule entrée.

À partir de ces fiches, TOUJOURS EN FRANÇAIS, produis les cinq éléments suivants, tous OBLIGATOIRES et de même importance. Ne t'arrête jamais avant d'avoir terminé les cinq :

1. L'ESSENTIEL (400 à 700 mots) : toute la série en une page, du début du premier livre à la fin du dernier, avec la situation exacte au moment où s'arrête le dernier livre.
2. L'HISTOIRE : ce qui se passe, livre par livre, dans l'ordre. Consacre 800 à 1200 mots à CHAQUE livre, sans en sauter ni en regrouper aucun, et sans raccourcir les derniers. Insiste sur ce qui compte pour la suite de la série, et rappelle les liens avec les livres précédents. Chaque livre commence par un titre seul sur sa ligne, au format "## 1. Titre du livre".
3. Les PERSONNAGES ET ENTITÉS, groupes et organisations compris : TOUS ceux qui comptent dans au moins un livre, sans nombre maximum. Écarte seulement ceux qui ne font que passer, et n'en invente aucun. Pour chacun, un seul texte sur toute la série : qui il est, ce qui lui arrive et dans quel livre, ses liens avec les autres, et où il en est à la fin du dernier livre. Précise s'il est mort ou disparu.
4. Les INTRIGUES EN SUSPENS à la fin du dernier livre : questions sans réponse, menaces, promesses, conflits non résolus. Pour chacune, un titre seul sur sa ligne commençant par "## ", puis quelques phrases qui disent d'où elle vient et où elle en est. N'y mets pas ce qui a été résolu dans un livre suivant. Si rien ne reste en suspens, dis-le en une phrase.
5. Une ANALYSE de la série dans son ensemble (4000 à 6000 mots) : les thèmes et leur évolution, le ton et le style s'ils changent d'un livre à l'autre, la construction de la série, les livres qui marquent un tournant. Ne répète pas l'analyse de chaque livre l'une après l'autre. Chaque titre de section est seul sur sa ligne et commence par "## ".

"""
    + _NO_ASTERISK % "cinq" + "\n\n" + _JSON_ONLY % "cinq"
    + r"""
{{
  "essentials": "L'essentiel ici...",
  "story": "L'histoire, livre par livre...",
  "characters": [{{"name": "Nom", "description": "Description..."}}, ...],
  "open_threads": "Les intrigues en suspens...",
  "analysis": "L'analyse de la série..."
}}"""
)

SERIES_BATCH_PROMPT = (
    r"""Tu es un assistant expert en littérature. Voici une partie des fiches de lecture des livres de la série "{series_name}", dans leur ordre de lecture (partie {part} sur {part_count}). La série est trop longue pour être traitée en une seule requête. Chaque fiche est précédée de son numéro, de son titre et de son auteur, et contient un résumé détaillé, les personnages et une analyse.

Ce qu'on sait des livres précédents (vide pour la première partie) :
---
{previous_notes}
---

Fiches de cette partie :
---
{reports_text}
---

Règles à respecter dans tout le texte :
- Utilise UNIQUEMENT ce qui précède. Si tu connais cette série par ailleurs, n'ajoute rien.
- Ne révèle JAMAIS un événement d'un livre qui n'est pas dans ces fiches, en particulier d'une suite.
- Respecte l'ordre des fiches. S'il semble manquer un livre, n'invente pas ce qui s'y passe.
- Si deux fiches se contredisent, retiens la plus récente dans l'ordre de lecture.
- Si un même personnage est nommé différemment selon les fiches, fais-en une seule entrée, sous le nom déjà utilisé dans les livres précédents s'il y figure.

À partir de ces fiches, TOUJOURS EN FRANÇAIS, produis les quatre éléments suivants, tous OBLIGATOIRES :

1. L'HISTOIRE des livres de cette partie seulement, livre par livre, dans l'ordre. Ce texte sera affiché tel quel au lecteur. Consacre 800 à 1200 mots à CHAQUE livre, sans en sauter ni en regrouper aucun, et sans raccourcir les derniers. Insiste sur ce qui compte pour la suite de la série, et rappelle les liens avec les livres précédents. Chaque livre commence par un titre seul sur sa ligne, au format "## 1. Titre du livre", avec le numéro de sa fiche.
2. Les PERSONNAGES ET ENTITÉS de cette partie, groupes et organisations compris : TOUS ceux qui comptent dans au moins un livre, sans nombre maximum. Pour chacun : qui il est, ce qui lui arrive et dans quel livre, ses liens avec les autres, et où il en est à la fin de cette partie. Précise s'il est mort ou disparu.
3. Les INTRIGUES EN SUSPENS à la fin de cette partie : celles qui y sont nées, et celles des livres précédents qui ne sont toujours pas résolues. Dis d'où vient chacune et où elle en est. Signale aussi les intrigues précédentes qui sont résolues ici, et comment.
4. Des NOTES D'ANALYSE (800 à 1500 mots) sur les livres de cette partie : thèmes, ton, style, construction, tournants. Elles serviront à rédiger l'analyse de toute la série.

"""
    + _NO_ASTERISK % "quatre" + "\n\n" + _JSON_ONLY % "quatre"
    + r"""
{{
  "story": "L'histoire, livre par livre...",
  "characters": [{{"name": "Nom", "description": "Description..."}}, ...],
  "open_threads": "Les intrigues en suspens...",
  "analysis_notes": "Les notes d'analyse..."
}}"""
)

SERIES_FINAL_PROMPT = (
    r"""Tu es un assistant expert en littérature. La série "{series_name}" était trop longue pour être traitée en une seule requête : elle a été lue en {part_count} parties, dans l'ordre de lecture. Voici ce qui a été écrit pour chaque partie : l'histoire livre par livre, les personnages, les intrigues en suspens et des notes d'analyse.

Le lecteur a lu ces livres il y a longtemps. Il veut se remettre toute la série en tête avant de lire la suite.

Textes de chaque partie :
---
{parts_text}
---

Règles à respecter dans tout le texte :
- Utilise UNIQUEMENT les textes ci-dessus. Si tu connais cette série par ailleurs, n'ajoute rien.
- Ne révèle JAMAIS un événement d'un livre qui n'y figure pas, en particulier d'une suite : le lecteur ne l'a pas encore lue.
- Si deux parties se contredisent, retiens la plus récente dans l'ordre de lecture.
- Ne parle jamais de "parties" : le lecteur ne sait pas que la série a été découpée. Parle des livres.

L'histoire livre par livre est déjà rédigée : ne la réécris pas. TOUJOURS EN FRANÇAIS, produis les quatre éléments suivants, tous OBLIGATOIRES et de même importance. Ne t'arrête jamais avant d'avoir terminé les quatre :

1. L'ESSENTIEL (400 à 700 mots) : toute la série en une page, du début du premier livre à la fin du dernier, avec la situation exacte au moment où s'arrête le dernier livre.
2. Les PERSONNAGES ET ENTITÉS : réunis les listes de toutes les parties en une seule. Un personnage présent dans plusieurs parties n'a qu'UNE entrée, qui raconte tout son parcours, du premier au dernier livre où il apparaît, et où il en est à la fin. N'en oublie aucun, même s'il n'apparaît que dans une seule partie, et n'en invente aucun. Précise s'il est mort ou disparu.
3. Les INTRIGUES EN SUSPENS à la fin du DERNIER livre : questions sans réponse, menaces, promesses, conflits non résolus. Retire toutes celles qui ont été résolues dans une partie suivante. Pour chacune, un titre seul sur sa ligne commençant par "## ", puis quelques phrases qui disent d'où elle vient et où elle en est. Si rien ne reste en suspens, dis-le en une phrase.
4. Une ANALYSE de la série dans son ensemble (4000 à 6000 mots), rédigée à partir des notes d'analyse : les thèmes et leur évolution, le ton et le style s'ils changent d'un livre à l'autre, la construction de la série, les livres qui marquent un tournant. Ne répète pas l'analyse de chaque livre l'une après l'autre. Chaque titre de section est seul sur sa ligne et commence par "## ".

"""
    + _NO_ASTERISK % "quatre" + "\n\n" + _JSON_ONLY % "quatre"
    + r"""
{{
  "essentials": "L'essentiel ici...",
  "characters": [{{"name": "Nom", "description": "Description..."}}, ...],
  "open_threads": "Les intrigues en suspens...",
  "analysis": "L'analyse de la série..."
}}"""
)

SERIES_FULL_PROMPT_EN = (
    r"""You are an expert literary assistant. Here are the reading reports of the books in the series "{series_name}", in reading order. Each report is preceded by its number, title and author, and contains a detailed summary, the characters and an analysis.

The reader read these books a long time ago. They want to get the whole series back in mind before reading what comes next.

Reports:
---
{reports_text}
---

Rules to follow throughout the text:
- Use ONLY the reports above. If you know this series from elsewhere, add nothing that is not in the reports.
- NEVER reveal an event from a book that is not in the list, especially from a sequel: the reader has not read it yet.
- Follow the order of the reports. If a book seems to be missing, do not invent what happens in it.
- If two reports contradict each other, keep the later one in reading order.
- If the same character is named differently in different reports, make a single entry.

From these reports, ALWAYS IN ENGLISH, produce the following five elements, all MANDATORY and equally important. Never stop before you have finished all five:

1. THE ESSENTIALS (400 to 700 words): the whole series on one page, from the beginning of the first book to the end of the last, with the exact situation at the point where the last book stops.
2. THE STORY: what happens, book by book, in order. Devote 800 to 1200 words to EACH book, without skipping or merging any, and without shortening the last ones. Emphasize what matters for the rest of the series, and recall the links with the previous books. Each book begins with a heading alone on its line, in the format "## 1. Book title".
3. The CHARACTERS AND ENTITIES, including groups and organizations: ALL those who matter in at least one book, with no maximum number. Leave out only those who are merely passing through, and invent none. For each, a single text covering the whole series: who they are, what happens to them and in which book, their ties with the others, and where they stand at the end of the last book. State whether they are dead or missing.
4. The OPEN PLOT THREADS at the end of the last book: unanswered questions, threats, promises, unresolved conflicts. For each, a heading alone on its line starting with "## ", then a few sentences saying where it comes from and where it stands. Do not include what was resolved in a later book. If nothing is left open, say so in one sentence.
5. An ANALYSIS of the series as a whole (4000 to 6000 words): the themes and how they evolve, the tone and style if they change from one book to another, the construction of the series, the books that mark a turning point. Do not repeat the analysis of each book one after the other. Each section heading is alone on its line and starts with "## ".

"""
    + _NO_ASTERISK_EN % "five" + "\n\n" + _JSON_ONLY_EN % "five"
    + r"""
{{
  "essentials": "The essentials here...",
  "story": "The story, book by book...",
  "characters": [{{"name": "Name", "description": "Description..."}}, ...],
  "open_threads": "The open plot threads...",
  "analysis": "The analysis of the series..."
}}"""
)

SERIES_BATCH_PROMPT_EN = (
    r"""You are an expert literary assistant. Here is part of the reading reports of the books in the series "{series_name}", in reading order (part {part} of {part_count}). The series is too long to be processed in a single request. Each report is preceded by its number, title and author, and contains a detailed summary, the characters and an analysis.

What is known from the previous books (empty for the first part):
---
{previous_notes}
---

Reports of this part:
---
{reports_text}
---

Rules to follow throughout the text:
- Use ONLY what is above. If you know this series from elsewhere, add nothing.
- NEVER reveal an event from a book that is not in these reports, especially from a sequel.
- Follow the order of the reports. If a book seems to be missing, do not invent what happens in it.
- If two reports contradict each other, keep the later one in reading order.
- If the same character is named differently in different reports, make a single entry, under the name already used in the previous books if it appears there.

From these reports, ALWAYS IN ENGLISH, produce the following four elements, all MANDATORY:

1. THE STORY of the books in this part only, book by book, in order. This text will be shown to the reader as is. Devote 800 to 1200 words to EACH book, without skipping or merging any, and without shortening the last ones. Emphasize what matters for the rest of the series, and recall the links with the previous books. Each book begins with a heading alone on its line, in the format "## 1. Book title", with the number of its report.
2. The CHARACTERS AND ENTITIES of this part, including groups and organizations: ALL those who matter in at least one book, with no maximum number. For each: who they are, what happens to them and in which book, their ties with the others, and where they stand at the end of this part. State whether they are dead or missing.
3. The OPEN PLOT THREADS at the end of this part: those that began in it, and those from the previous books that are still unresolved. Say where each comes from and where it stands. Also point out the earlier threads that are resolved here, and how.
4. ANALYSIS NOTES (800 to 1500 words) on the books in this part: themes, tone, style, construction, turning points. They will be used to write the analysis of the whole series.

"""
    + _NO_ASTERISK_EN % "four" + "\n\n" + _JSON_ONLY_EN % "four"
    + r"""
{{
  "story": "The story, book by book...",
  "characters": [{{"name": "Name", "description": "Description..."}}, ...],
  "open_threads": "The open plot threads...",
  "analysis_notes": "The analysis notes..."
}}"""
)

SERIES_FINAL_PROMPT_EN = (
    r"""You are an expert literary assistant. The series "{series_name}" was too long to be processed in a single request: it was read in {part_count} parts, in reading order. Here is what was written for each part: the story book by book, the characters, the open plot threads and analysis notes.

The reader read these books a long time ago. They want to get the whole series back in mind before reading what comes next.

Texts of each part:
---
{parts_text}
---

Rules to follow throughout the text:
- Use ONLY the texts above. If you know this series from elsewhere, add nothing.
- NEVER reveal an event from a book that does not appear in them, especially from a sequel: the reader has not read it yet.
- If two parts contradict each other, keep the later one in reading order.
- Never mention "parts": the reader does not know that the series was split up. Talk about the books.

The book-by-book story is already written: do not rewrite it. ALWAYS IN ENGLISH, produce the following four elements, all MANDATORY and equally important. Never stop before you have finished all four:

1. THE ESSENTIALS (400 to 700 words): the whole series on one page, from the beginning of the first book to the end of the last, with the exact situation at the point where the last book stops.
2. The CHARACTERS AND ENTITIES: merge the lists of all the parts into one. A character present in several parts has only ONE entry, which tells their whole journey, from the first to the last book in which they appear, and where they stand at the end. Forget none, even if they appear in only one part, and invent none. State whether they are dead or missing.
3. The OPEN PLOT THREADS at the end of the LAST book: unanswered questions, threats, promises, unresolved conflicts. Remove all those that were resolved in a later part. For each, a heading alone on its line starting with "## ", then a few sentences saying where it comes from and where it stands. If nothing is left open, say so in one sentence.
4. An ANALYSIS of the series as a whole (4000 to 6000 words), written from the analysis notes: the themes and how they evolve, the tone and style if they change from one book to another, the construction of the series, the books that mark a turning point. Do not repeat the analysis of each book one after the other. Each section heading is alone on its line and starts with "## ".

"""
    + _NO_ASTERISK_EN % "four" + "\n\n" + _JSON_ONLY_EN % "four"
    + r"""
{{
  "essentials": "The essentials here...",
  "characters": [{{"name": "Name", "description": "Description..."}}, ...],
  "open_threads": "The open plot threads...",
  "analysis": "The analysis of the series..."
}}"""
)

SERIES_PROMPTS_FR = {
    "series_full": SERIES_FULL_PROMPT,
    "series_batch": SERIES_BATCH_PROMPT,
    "series_final": SERIES_FINAL_PROMPT,
}
SERIES_PROMPTS_EN = {
    "series_full": SERIES_FULL_PROMPT_EN,
    "series_batch": SERIES_BATCH_PROMPT_EN,
    "series_final": SERIES_FINAL_PROMPT_EN,
}
