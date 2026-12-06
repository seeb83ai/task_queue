Task Queue Service

Service um Ideen und Tasks zu verwalten, die parallel von LLM Agents (Claude Code) geplant, implementiert und überprüft werden.

Der Service soll mehrere Prozesse parallel laufen lassen, die verschiedene Aufgaben ausfüllen. Jeder Schritt is konfigurierbar und kann wiederrum mehrere Subprozesse oder Agents parallel starten.

Der Service läuft lokal.
Die Kommunikation zwischen den einzelnen Schritten erfolgt über eine odere mehrere Queues mit Messages verschiedener Priorität
Die Aufgaben, der Status, Beschreibung, Memory erfolgt in einer lokalen sqlite DB (oder markdown files falls einfacher zu implementieren)
Zu jeder Zeit wird für die Messages / Tasks vermerkt, ob diese von anderen Tasks geblockt werden
Zu jeder Zeit wird für jede Message / Task gespeichert, welchen Status dieser hat, welcher Prozess, Subprozess, Agent zuständig ist, so dass nach einem Stop, Ausfall oder Neustart die Arbeit weitergeführt werden kann

Die Tools werden per Config konfiguriert und aktiviert (Ticketsystem Jira, Ticketsystem Files ; Github ; Gitlab)
Schritt 4 und 5 lassen sich für Github / Gitlab individuell einstellen (zum Beispiel automerge in Gitlab aber nicht in Github)

Verwende Module, so dass weitere Ticketsysteme oder Versionierungssysteme leicht angebunden werden können

Verwende Deep Modules.

Der Status der einzelnen Queues und Schritte soll in einer modernen HTML Seite möglich sein.

Möglichst viele Schritte / Abfragen sollen determistisch erfolgen (zum Beispiel laden von Tickets, Ticket Status, blockiert von, Merge Request Status etc. um LLM Token zu sparen). Agenten laufen als Subprozess, mit genau dem Kontext und Model den sie benötigen auch um Token zu optimieren, bei sher guten Ergebnissen

Sprache vom Service und der Oberfäche ist Englisch

Schritt 1:

- Aufgaben / Ideen einpriorisieren
- Aufgaben / Ideen oder konkrete Jira Taks, Github Issue, Gitlab Issues können vom User per CLI oder von einem Agenten erzeugt werden

Schritt 2:

- jede Aufgabe wird von einer LLM (claude --bg) geplant, mit /grill-me Session (user beantwortet fragen über das claude agents interface)
- Das Ziel ist ein Plan und/oder Spec, so dass die Aufgabe im nachfolgenden Schritt möglichst ohne Unterbrechungne durchgeführt werden kann

Schritt 3:

- die Aufgaben werden per claude --bg implementiert
- Default Config: max 5 agents parallel

Schritt 4:

- Pull Requests / Merge Requests werden beobachtet, Test/code repariert, wenn die Pipeline fehlschlägt, Review Kommentare bearbeitet, rebase auf default branch
- Ziel: Tasks können am Ende nach menschlichem Review gemerged werden

Schritt 5 (falls aktiv)

- merge von erfolgreichen, approved Merge / Pull Requests