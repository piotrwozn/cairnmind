"""What a person reads from an installation that only connects to a database server, when a command would manage the
engine, the server does not answer, the mode was saved or two settings name different addresses (#595).

English is the source (``Said`` sentences, storage/said.py: the exception's text, the logs and every JSON stay English),
``MESSAGES`` holds the Polish for the terminal catalog. A value is an address, a path, a command or a setting name.
"""
from __future__ import annotations

ADDRESS_NOT_VALID = "an address that is not valid"

WHY_SETTING = "arcade_connect_url names that address"
WHY_REMOTE = "that address is not on this machine"
WHY_HTTPS = "that address is https, which the engine Cairnmind manages never serves"

# The things a command would do to an engine: the {action} of REFUSAL (refusal(settings, action) is given one of these).
ACTION_INSTALL = "install an engine"
ACTION_START = "start an engine"
ACTION_STOP = "stop an engine"
ACTION_DATABASE = "create or drop a database"

REFUSAL = ("This installation only connects to ArcadeDB at {address} ({why}); it does not {action}. The server is "
           "installed, started and stopped where it runs (see {guide}). `cairnmind engine status` shows whether it "
           "answers and which version it runs.")
MANAGED_ONLY = ("{what} creates and drops temporary databases. {refusal} Run it on an installation with the engine on "
                "this machine.")
UNAVAILABLE = ("ArcadeDB at {address} is unavailable{reason}. This installation only connects to it ({why}) and starts "
               "no engine of its own: start the server where it runs, or check the address, the network and a "
               "port-forward or tunnel in between.")
SAVED_NOTE = ("Saved arcade_connect_url = {address} in {path}: this data directory is connect-only from now on, also "
              "for a command started without the variable. To go back to the engine Cairnmind manages, remove "
              "arcade_connect_url from that file and unset the variable.")

CERTIFICATE_REFUSED = ("The certificate of ArcadeDB at {url} could not be verified; name a private certificate "
                       "authority with arcade_ca_file")
CONNECT_NOT_AN_ADDRESS = "arcade_connect_url must be an address, such as https://db.example:2490."
CONNECT_AND_URL_DIFFER = ("CAIRNMIND_ARCADE_URL and arcade_connect_url (CAIRNMIND_ARCADE_CONNECT_URL) name different "
                          "database addresses; set only one of them.")

MESSAGES = {
    ADDRESS_NOT_VALID: "adres, który nie jest poprawny",
    WHY_SETTING: "wskazuje go arcade_connect_url",
    WHY_REMOTE: "ten adres nie jest na tym komputerze",
    WHY_HTTPS: "ten adres używa https, którego silnik zarządzany przez Cairnmind nigdy nie obsługuje",
    ACTION_INSTALL: "instaluje silnika",
    ACTION_START: "uruchamia silnika",
    ACTION_STOP: "zatrzymuje silnika",
    ACTION_DATABASE: "tworzy ani nie usuwa bazy",
    REFUSAL: ("Ta instalacja tylko się łączy z ArcadeDB pod adresem {address} ({why}); nie {action}. Serwer jest "
              "instalowany, uruchamiany i zatrzymywany tam, gdzie działa (zob. {guide}). `cairnmind engine status` "
              "pokazuje, czy odpowiada i w jakiej wersji działa."),
    MANAGED_ONLY: ("{what} tworzy i usuwa tymczasowe bazy. {refusal} Uruchom to polecenie w instalacji z silnikiem "
                   "na tym komputerze."),
    UNAVAILABLE: ("ArcadeDB pod adresem {address} jest niedostępna{reason}. Ta instalacja tylko się z nią łączy "
                  "({why}) i nie uruchamia własnego silnika: uruchom serwer tam, gdzie działa, albo sprawdź adres, "
                  "sieć oraz przekierowanie portu lub tunel po drodze."),
    SAVED_NOTE: ("Zapisano arcade_connect_url = {address} w {path}: ten katalog danych od teraz tylko się łączy z "
                 "bazą, także dla polecenia uruchomionego bez tej zmiennej. Aby wrócić do silnika zarządzanego przez "
                 "Cairnmind, usuń arcade_connect_url z tego pliku i usuń tę zmienną ze środowiska."),
    CERTIFICATE_REFUSED: ("Nie udało się zweryfikować certyfikatu ArcadeDB pod adresem {url}; wskaż prywatny urząd "
                          "certyfikacji w arcade_ca_file"),
    CONNECT_NOT_AN_ADDRESS: "arcade_connect_url musi być adresem, na przykład https://db.example:2490.",
    CONNECT_AND_URL_DIFFER: ("CAIRNMIND_ARCADE_URL i arcade_connect_url (CAIRNMIND_ARCADE_CONNECT_URL) wskazują różne "
                             "adresy bazy danych; ustaw tylko jedno z nich."),
}
