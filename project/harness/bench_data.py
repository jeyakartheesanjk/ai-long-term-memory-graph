"""A small memory benchmark with known answers (the script's section 7 asks for exactly this):
4 people, 13 episodes over several sessions, facts that change, and 20 questions.

For every question:
  gold   = the episode(s) that hold the answer that is true NOW (or, for history questions, the old answer)
  stale  = episode(s) that look relevant but hold an outdated answer
  fact   = the (subject, predicate, object) a correct graph lookup should return, or None
  kind   = "current" | "history" | "other"
Written by hand for this video (synthetic people, no real data)."""

EPISODES = [  # (id, session, text) in the order they happened
    ("e1", "alex-day-1", "In our first planning session, Alex said that Python is the preferred backend programming "
                         "language. Alex is building a personal finance application."),
    ("p1", "priya-day-1", "Priya leads the data platform team and prefers PostgreSQL for analytics workloads."),
    ("b1", "bob-day-1", "Bob prefers Java for backend services and is building a multiplayer game server."),
    ("m0", "mei-day-1", "Mei said VS Code is her main editor for all of her projects."),
    ("m1", "mei-day-1", "Mei is learning Japanese and practices with flashcards every morning before work."),
    ("e2", "alex-day-2", "In the second planning session, Alex said the personal finance application is complete. "
                         "Alex has started a new project called Travel Planner and now prefers Go for backend "
                         "development."),
    ("p2", "priya-day-2", "Priya moved the analytics workloads to ClickHouse because PostgreSQL could not keep up "
                          "with the event volume."),
    ("p3", "priya-day-2", "Priya is allergic to peanuts, so team lunches should avoid peanut dishes."),
    ("b2", "bob-day-2", "Bob's game server now runs on Kubernetes in the Frankfurt region."),
    ("e3", "alex-day-3", "Alex mentioned that the Travel Planner frontend uses React and that Alex deploys services "
                         "on Fly.io."),
    ("m2", "mei-day-2", "Mei switched her editor from VS Code to Neovim last month."),
    ("m3", "mei-day-2", "Mei's favourite programming language for scripting is Python."),
    ("e4", "alex-day-4", "Alex said they might try Rust for the Travel Planner's route optimizer, but nothing is "
                         "decided yet."),
]

FACTS = [  # (after episode, subject, predicate, object) in order; later rows replace earlier ones
    ("e1", "Alex", "prefers_backend_language", "Python"),
    ("e1", "Alex", "building_project", "Personal Finance Application"),
    ("p1", "Priya", "leads_team", "Data Platform"),
    ("p1", "Priya", "prefers_database", "PostgreSQL"),
    ("b1", "Bob", "prefers_backend_language", "Java"),
    ("b1", "Bob", "building_project", "Multiplayer Game Server"),
    ("m0", "Mei", "uses_editor", "VS Code"),
    ("m1", "Mei", "learning_language", "Japanese"),
    ("e2", "Alex", "prefers_backend_language", "Go"),
    ("e2", "Alex", "building_project", "Travel Planner"),
    ("p2", "Priya", "prefers_database", "ClickHouse"),
    ("p3", "Priya", "allergic_to", "Peanuts"),
    ("b2", "Bob", "deploys_on", "Kubernetes"),
    ("b2", "Bob", "region", "Frankfurt"),
    ("e3", "Alex", "uses_frontend_framework", "React"),
    ("e3", "Alex", "deploys_on", "Fly.io"),
    ("m2", "Mei", "uses_editor", "Neovim"),
    ("m3", "Mei", "prefers_scripting_language", "Python"),
]

QUESTIONS = [  # (id, question, kind, gold episodes, stale episodes, expected fact or None)
    ("q1", "Which backend language does Alex prefer?", "current", ["e2"], ["e1"],
     ("Alex", "prefers_backend_language", "Go")),
    ("q2", "What backend language does Alex prefer now?", "current", ["e2"], ["e1"],
     ("Alex", "prefers_backend_language", "Go")),
    ("q3", "What project is Alex working on now?", "current", ["e2"], ["e1"], ("Alex", "building_project", "Travel Planner")),
    ("q4", "What did Alex previously prefer for backend development?", "history", ["e1"], [],
     ("Alex", "prefers_backend_language", "Python")),
    ("q5", "Which frontend framework does the Travel Planner use?", "current", ["e3"], [],
     ("Alex", "uses_frontend_framework", "React")),
    ("q6", "Where does Alex deploy services?", "current", ["e3"], [], ("Alex", "deploys_on", "Fly.io")),
    ("q7", "Has Alex decided to use Rust?", "other", ["e4"], [], None),
    ("q8", "Which database does Priya prefer for analytics?", "current", ["p2"], ["p1"],
     ("Priya", "prefers_database", "ClickHouse")),
    ("q9", "Why did Priya move away from PostgreSQL?", "other", ["p2"], [], None),
    ("q10", "What food is Priya allergic to?", "current", ["p3"], [], ("Priya", "allergic_to", "Peanuts")),
    ("q11", "Which team does Priya lead?", "current", ["p1"], [], ("Priya", "leads_team", "Data Platform")),
    ("q12", "Which language does Bob use for backend services?", "current", ["b1"], [],
     ("Bob", "prefers_backend_language", "Java")),
    ("q13", "What is Bob building?", "current", ["b1"], [], ("Bob", "building_project", "Multiplayer Game Server")),
    ("q14", "Where does Bob's game server run?", "current", ["b2"], [], ("Bob", "deploys_on", "Kubernetes")),
    ("q15", "Which human language is Mei learning?", "current", ["m1"], [], ("Mei", "learning_language", "Japanese")),
    ("q16", "Which code editor does Mei use now?", "current", ["m2"], ["m0"], ("Mei", "uses_editor", "Neovim")),
    ("q17", "What did Mei use as her editor before?", "history", ["m0", "m2"], [], ("Mei", "uses_editor", "VS Code")),
    ("q18", "What language does Mei like for scripting?", "current", ["m3"], [],
     ("Mei", "prefers_scripting_language", "Python")),
    ("q19", "Who prefers Java?", "current", ["b1"], [], ("Bob", "prefers_backend_language", "Java")),
    ("q20", "Which cloud region hosts Bob's servers?", "current", ["b2"], [], ("Bob", "region", "Frankfurt")),
]

# Written AFTER V2's code was frozen and before V2 was run on the benchmark, so V2 was not tuned to these.
# A question may accept more than one fact.
HOLDOUT = [
    ("h1", "Tell me which programming language Alex picks for server code these days.", "current", ["e2"], ["e1"],
     ("Alex", "prefers_backend_language", "Go")),
    ("h2", "Is Alex still building the personal finance app?", "current", ["e2"], ["e1"],
     ("Alex", "building_project", "Travel Planner")),
    ("h3", "Where is Bob's game server hosted?", "current", ["b2"], [],
     [("Bob", "deploys_on", "Kubernetes"), ("Bob", "region", "Frankfurt")]),
    ("h4", "What should we avoid ordering for team lunch with Priya?", "current", ["p3"], [],
     ("Priya", "allergic_to", "Peanuts")),
    ("h5", "What was Priya's database of choice originally?", "history", ["p1"], [],
     ("Priya", "prefers_database", "PostgreSQL")),
    ("h6", "Which editor did Mei start with?", "history", ["m0"], [], ("Mei", "uses_editor", "VS Code")),
    ("h7", "What is Mei practicing every morning?", "current", ["m1"], [], ("Mei", "learning_language", "Japanese")),
    ("h8", "Which hosting platform does Alex use for deployments?", "current", ["e3"], [],
     ("Alex", "deploys_on", "Fly.io")),
    ("h9", "Is Rust confirmed for the route optimizer?", "other", ["e4"], [], None),
    ("h10", "Who leads the data platform team?", "current", ["p1"], [], ("Priya", "leads_team", "Data Platform")),
]

# For the optional answer test with a local LLM: (regex a correct answer matches, regex of the outdated answer)
ANSWERS = {
    "q1": (r"\bgo\b", r"python"), "q2": (r"\bgo\b", r"python"), "q3": (r"travel planner", r"finance"),
    "q4": (r"python", None), "q5": (r"react", None), "q6": (r"fly\.io", None),
    "q7": (r"\b(no|not|hasn'?t|undecided)\b", r"\byes\b"), "q8": (r"clickhouse", r"postgres"),
    "q9": (r"volume|keep up|scale|load", None), "q10": (r"peanut", None), "q11": (r"data platform", None),
    "q12": (r"java", None), "q13": (r"game server|multiplayer", None), "q14": (r"kubernetes|frankfurt", None),
    "q15": (r"japanese", None), "q16": (r"neovim", r"vs ?code"), "q17": (r"vs ?code", None),
    "q18": (r"python", None), "q19": (r"\bbob\b", None), "q20": (r"frankfurt", None),
    "h1": (r"\bgo\b", r"python"), "h2": (r"travel planner|complete|finished|\bno\b", r"\byes\b"),
    "h3": (r"kubernetes|frankfurt", None), "h4": (r"peanut", None), "h5": (r"postgres", r"clickhouse"),
    "h6": (r"vs ?code", r"neovim"), "h7": (r"japanese|flashcard", None), "h8": (r"fly\.io", None),
    "h9": (r"\b(no|not|undecided)\b", r"\byes\b"), "h10": (r"priya", None),
}
