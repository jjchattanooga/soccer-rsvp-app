 
from sheets import get_worksheet

def test_memberships():
    sheet = get_worksheet("Memberships")
    rows = sheet.get_all_records()
    print("✅ Memberships:")
    for row in rows:
        print(row)

def test_games():
    sheet = get_worksheet("Games")
    rows = sheet.get_all_records()
    print("\n✅ Games:")
    for row in rows:
        print(row)

if __name__ == "__main__":
    test_memberships()
    test_games()
