from dataclasses import dataclass, field

COUNTRY_IDS = {"cz": 60, "sk": 202}
MAX_ROWS = 10
MIN_SPACING = 4
MAX_OCCURRENCES = 2
MIN_PRIORITY = 1
MAX_PRIORITY = 4
CAPACITY_EXCEPTIONS = {"Plná velikost 1": 1, "Plná velikost 2": 1, "Plná velikost 3": 1, "Náš výběr": 5}

@dataclass(frozen=True, slots=True) #díky dekorátoru není třeba psát __init__ protože si to python vytvoří sám na pozadí, frozen zaručuje, že objekt po vytvoření nelze nijak měnit; pevný slot v paměti místo dynamického dict, slots vytvoří čistě čtecí lehký objekt a šetří tím ram
class Film:
    id: int
    title: str
    priority: int
    categories: tuple[str, ...] #kvůli zmrazení immutable tuple a je to seznam kategorií, do kterých daný film patří
    region: tuple[str, ...] = ("cz", "sk") #pro kterou zemi je film zveřejněn, pokud nezadáno, tak automatická dostupnost pro obě země
    
@dataclass(frozen=True, slots=True)
class CategoryRule:
    name: str #vždy název jedné kategorie
    capacity: int #kolik místa v ní je; toto číslo zůstává stejné celou dobu, protože nejde o údaj aktuálního naplnění, ale prostě jen celkové kapacity kategorie
    
@dataclass(slots=True)
class LayoutResult:
    result_table: list[list[str]] #výsledná tabulka pro zobrazení v gui
    id_table: list[list[int | None]] #stejná tabulka, ale jen pro vnitřní logiku a obsahuje pouze id filmů
    category_counts: dict[str, int] #kolik filmů je v jaké kategorii
    used_films: set[int] #použité id filmů, tzn. jestli už film byl zařazen
    unassigned_films: list[tuple[Film, str]] = field(default_factory=list) #nepřiřazené filmy a důvod proč; field se stará o to, aby se při každém vytvoření nového objektu vytvořil nový prázdný seznam s novou adresou v paměti
    message: str = ""
    
    @property #navenek se chová jako proměnná která ukazuje kolik filmů je aktuálně zařazeno
    def total_placed(self) -> int:
        return sum(self.category_counts.values())
    
    def clone(self) -> "LayoutResult": # rychlá nezávislá kopie rozvržení, NEklonuje neměnné objekty Film
        return LayoutResult([list(row) for row in self.result_table], [list(row) for row in self.id_table], dict(self.category_counts), set(self.used_films), list(self.unassigned_films), self.message)