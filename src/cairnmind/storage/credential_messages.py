"""What a person reads when the database password, its file or the address it is used with is refused (#593).

English is the source (``Said`` sentences, storage/said.py: the exception's text, the logs and every JSON stay English),
``MESSAGES`` holds the Polish for the terminal catalog. A value is a setting name, a path, an address, a user, a host or a
limit, never a password, a token or the content of a password file.
"""
# ruff: noqa: S105 - every constant here is a sentence of guidance, not a secret
from __future__ import annotations

PASSWORD_HELP = ("set CAIRNMIND_ARCADE_PASSWORD, or name a private file (mode 0600) with "
                 "arcade_password_file in config.json")
LINK_RULE = ("a link is followed only as Kubernetes mounts a secret: NAME -> ..data/NAME, and ..data -> a "
             "folder beside it whose name starts with ..; no other link is followed")
UNKNOWN_ERROR = "unknown error"
JOIN_AND = "{p0} and {p1}"

SETTING_NOT_ABSOLUTE = "{setting} must be an absolute path."
FILE_IS_LINK = "{setting} names {path}, a symbolic link: {rule}."
FILE_IS_FOLDER = "{setting} names {path}, which must be a regular file of this user."
FILE_MISSING = "{setting} names {path}, which does not exist."
FILE_UNOPENABLE = "{setting} names {path}, which cannot be opened ({reason})."
MOUNTED_NOT_PRIVATE = ("{setting} names {path}, a mounted secret whose file must be a regular file of this user that "
                       "group and others cannot read (defaultMode 0400 in Kubernetes) and at most {limit} bytes.")
FILE_NOT_PRIVATE = ("{setting} names {path}, which must be a regular file of this user with mode 0600 (chmod 600) and "
                    "at most {limit} bytes.")
FILE_NOT_ONE_LINE = "{setting} names {path}, which must hold one line of printable characters without spaces."
STORED_NOT_TEXT = "arcade_password in config.json must be text."

ADDRESS_INVALID = "{named} is not a valid address."
ADDRESS_SCHEME = "{named} must start with https:// (or http:// for this machine)."
ADDRESS_CARRIES = ("{named} must not carry a user, a password, a query or a fragment: the user is arcade_user and "
                   "the password comes from outside the address ({help}).")
CONNECT_NEEDS_PASSWORD = ("ArcadeDB at {address}, which this installation only connects to, needs the password set "
                          "where that server runs: {help}.{unset}")
PLAIN_HTTP = ("ArcadeDB on {host}, a host other than this machine, must be reached with https://; plain http:// is "
              "allowed only for 127.0.0.1, localhost and ::1.")
ROOT_REFUSED = ("ArcadeDB user root is refused for {host}, a host other than this machine. Create a user with rights "
                "on this database only (cairnmind db create-user) and set arcade_user.")
USER_NAME_INVALID = "arcade_user must be a user name of letters, digits, _ and -, starting with a letter."
PASSWORD_NOT_FOR_HOST = ("The password stored in config.json is used only for the engine on this machine, not for "
                         "{host}: {help}.")
PASSWORD_NEEDED = "ArcadeDB on {host} needs a password: {help}."
NOT_SET_EITHER = (" Not set either, or left at the default: {missing}. Set them in config.json, or as "
                  "CAIRNMIND_ARCADE_USER and CAIRNMIND_ARCADE_DATABASE, to the user and the database created for this "
                  "installation.")
USER_DEFAULT = "arcade_user ({user}, the default, would be used)"
DATABASE_DERIVED = ("arcade_database (the name {database}, derived from this data directory's path, would be used)")

NOTE_DATABASE_DERIVED = ("The database name is derived from this data directory's path. Another installation that "
                         "should use this database must set arcade_database (CAIRNMIND_ARCADE_DATABASE) to {database}.")
NOTE_PASSWORD_IN_CONFIG = ("The database password is stored in config.json. That is allowed for the engine on this "
                           "machine only; for a database on another host, {help}.")

NEW_USER_NAME = "Set arcade_user to the new user's name first (letters, digits, _ and -; not root)."
NEW_USER_PASSWORD_OUTSIDE = "The new user's password must come from outside config.json: {help}."
NEW_USER_PASSWORD_INVALID = "The new user's password must be one line of printable characters without spaces."
USER_NOT_CREATED = "The user {name} was not created: {message}"
USER_UNUSABLE = ("The user {name} already exists, and it cannot use the database {database} with the password this "
                 "installation reads. Each database gets its own user: set arcade_user to a new name and its password "
                 "({help}), then run `cairnmind db create-user` again. If this user was created for this database with "
                 "another password, set that password instead. Nothing was created.")
SIGN_IN_REFUSED = (". ArcadeDB at {address} did not accept the user {user}. If the database and this user were not "
                   "created yet, create them once: `cairnmind db create-user --admin-password-file FILE`. Otherwise "
                   "check arcade_user and the password this installation reads. ArcadeDB also refuses a user for "
                   "about 30 seconds after several failed sign-ins, even with the right password: if this worked "
                   "before, wait and try again.")

MISSING_DATABASE = ("The database {database} does not exist on ArcadeDB at {address}{whose}, and a connect-only "
                    "installation creates none.{derived} Create it once, with its user: `cairnmind db create-user "
                    "--admin-password-file FILE`.{rights}")
MISSING_WHOSE = ", or the user {user} has no rights on it"
MISSING_DERIVED = (" That name was derived from this data directory's path: to use a database another installation "
                   "created, set arcade_database (CAIRNMIND_ARCADE_DATABASE) to its name.")
MISSING_RIGHTS = (" If it exists, the user {user} has no rights on it: each database gets its own user, so set "
                  "arcade_user to the user created with it, or to a new name and its password and run create-user for "
                  "that one.")
CA_NOT_ABSOLUTE = "arcade_ca_file must be an absolute path."
CA_UNLOADABLE = "arcade_ca_file names {path}, which cannot be loaded as PEM certificates."

MESSAGES = {
    MISSING_DATABASE: ("Baza {database} nie istnieje w ArcadeDB pod adresem {address}{whose}, a instalacja, która "
                       "tylko się łączy, żadnej nie tworzy.{derived} Utwórz ją jednorazowo razem z jej "
                       "użytkownikiem: `cairnmind db create-user --admin-password-file FILE`.{rights}"),
    MISSING_WHOSE: ", albo użytkownik {user} nie ma do niej uprawnień",
    MISSING_DERIVED: (" Ta nazwa została wyprowadzona ze ścieżki tego katalogu danych: aby użyć bazy utworzonej przez "
                      "inną instalację, ustaw arcade_database (CAIRNMIND_ARCADE_DATABASE) na jej nazwę."),
    MISSING_RIGHTS: (" Jeśli istnieje, użytkownik {user} nie ma do niej uprawnień: każda baza ma własnego "
                     "użytkownika, więc ustaw arcade_user na użytkownika utworzonego razem z nią albo na nową nazwę i "
                     "jej hasło i uruchom create-user dla tego użytkownika."),
    CA_NOT_ABSOLUTE: "arcade_ca_file musi być ścieżką bezwzględną.",
    CA_UNLOADABLE: "arcade_ca_file wskazuje {path}, którego nie można wczytać jako certyfikatów PEM.",
    PASSWORD_HELP: ("ustaw zmienną CAIRNMIND_ARCADE_PASSWORD albo wskaż prywatny plik (tryb 0600) ustawieniem "
                    "arcade_password_file w config.json"),
    LINK_RULE: ("za dowiązaniem podąża się tylko tak, jak Kubernetes montuje sekret: NAME -> ..data/NAME oraz "
                "..data -> folder obok, którego nazwa zaczyna się od ..; za żadnym innym się nie podąża"),
    UNKNOWN_ERROR: "nieznany błąd",
    JOIN_AND: "{p0} i {p1}",
    SETTING_NOT_ABSOLUTE: "{setting} musi być ścieżką bezwzględną.",
    FILE_IS_LINK: "{setting} wskazuje {path}, czyli dowiązanie symboliczne: {rule}.",
    FILE_IS_FOLDER: "{setting} wskazuje {path}, a to musi być zwykły plik tego użytkownika.",
    FILE_MISSING: "{setting} wskazuje {path}, który nie istnieje.",
    FILE_UNOPENABLE: "{setting} wskazuje {path}, którego nie można otworzyć ({reason}).",
    MOUNTED_NOT_PRIVATE: ("{setting} wskazuje {path}, czyli zamontowany sekret, którego plik musi być zwykłym plikiem "
                          "tego użytkownika, niedostępnym do odczytu dla grupy i pozostałych (defaultMode 0400 w "
                          "Kubernetes), o rozmiarze najwyżej {limit} bajtów."),
    FILE_NOT_PRIVATE: ("{setting} wskazuje {path}, który musi być zwykłym plikiem tego użytkownika z trybem 0600 "
                       "(chmod 600), o rozmiarze najwyżej {limit} bajtów."),
    FILE_NOT_ONE_LINE: "{setting} wskazuje {path}, który musi zawierać jeden wiersz drukowalnych znaków bez spacji.",
    STORED_NOT_TEXT: "arcade_password w config.json musi być tekstem.",
    ADDRESS_INVALID: "{named} nie jest poprawnym adresem.",
    ADDRESS_SCHEME: "{named} musi zaczynać się od https:// (albo http:// dla tego komputera).",
    ADDRESS_CARRIES: ("{named} nie może zawierać użytkownika, hasła, zapytania ani fragmentu: użytkownik to "
                      "arcade_user, a hasło pochodzi spoza adresu ({help})."),
    CONNECT_NEEDS_PASSWORD: ("ArcadeDB pod adresem {address}, z którą ta instalacja tylko się łączy, wymaga hasła "
                             "ustawionego tam, gdzie działa ten serwer: {help}.{unset}"),
    PLAIN_HTTP: ("Z ArcadeDB na {host}, czyli na innym komputerze niż ten, trzeba łączyć się przez https://; zwykłe "
                 "http:// jest dozwolone tylko dla 127.0.0.1, localhost i ::1."),
    ROOT_REFUSED: ("Użytkownik root ArcadeDB jest odrzucany dla {host}, czyli innego komputera niż ten. Utwórz "
                   "użytkownika z uprawnieniami tylko do tej bazy (cairnmind db create-user) i ustaw arcade_user."),
    USER_NAME_INVALID: ("arcade_user musi być nazwą użytkownika złożoną z liter, cyfr, _ i -, zaczynającą się od "
                        "litery."),
    PASSWORD_NOT_FOR_HOST: ("Hasło zapisane w config.json jest używane tylko dla silnika na tym komputerze, a nie dla "
                            "{host}: {help}."),
    PASSWORD_NEEDED: "ArcadeDB na {host} wymaga hasła: {help}.",
    NOT_SET_EITHER: (" Nie ustawiono też (albo pozostawiono domyślne): {missing}. Ustaw je w config.json albo jako "
                     "CAIRNMIND_ARCADE_USER i CAIRNMIND_ARCADE_DATABASE, na użytkownika i bazę utworzone dla tej "
                     "instalacji."),
    USER_DEFAULT: "arcade_user ({user}, domyślny, zostałby użyty)",
    DATABASE_DERIVED: ("arcade_database (nazwa {database}, wyprowadzona ze ścieżki tego katalogu danych, zostałaby "
                       "użyta)"),
    NOTE_DATABASE_DERIVED: ("Nazwa bazy jest wyprowadzona ze ścieżki tego katalogu danych. Inna instalacja, która ma "
                            "używać tej bazy, musi ustawić arcade_database (CAIRNMIND_ARCADE_DATABASE) na {database}."),
    NOTE_PASSWORD_IN_CONFIG: ("Hasło bazy danych jest zapisane w config.json. Jest to dozwolone tylko dla silnika na "
                              "tym komputerze; dla bazy na innym komputerze: {help}."),
    NEW_USER_NAME: "Najpierw ustaw arcade_user na nazwę nowego użytkownika (litery, cyfry, _ i -; nie root).",
    NEW_USER_PASSWORD_OUTSIDE: "Hasło nowego użytkownika musi pochodzić spoza config.json: {help}.",
    NEW_USER_PASSWORD_INVALID: "Hasło nowego użytkownika musi być jednym wierszem drukowalnych znaków bez spacji.",
    USER_NOT_CREATED: "Użytkownik {name} nie został utworzony: {message}",
    USER_UNUSABLE: ("Użytkownik {name} już istnieje i nie może używać bazy {database} z hasłem, które czyta ta "
                    "instalacja. Każda baza ma własnego użytkownika: ustaw arcade_user na nową nazwę i jej hasło "
                    "({help}), a potem uruchom ponownie `cairnmind db create-user`. Jeśli ten użytkownik został "
                    "utworzony dla tej bazy z innym hasłem, ustaw zamiast tego to hasło. Nic nie zostało utworzone."),
    SIGN_IN_REFUSED: (". ArcadeDB pod adresem {address} nie przyjęła użytkownika {user}. Jeśli baza i ten użytkownik "
                      "nie zostały jeszcze utworzone, utwórz je jednorazowo: `cairnmind db create-user "
                      "--admin-password-file FILE`. W przeciwnym razie sprawdź arcade_user i hasło, które czyta ta "
                      "instalacja. ArcadeDB odrzuca też użytkownika przez około 30 sekund po kilku nieudanych "
                      "logowaniach, nawet z poprawnym hasłem: jeśli to działało wcześniej, poczekaj i spróbuj "
                      "ponownie."),
}
