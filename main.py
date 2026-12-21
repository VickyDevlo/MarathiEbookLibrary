from database.db import create_database
from sources.internet_archive import download_books

def main():
    print("MARATHI EBOOK LIBRARY")
    create_database()
    download_books()

if __name__ == "__main__":
    main()