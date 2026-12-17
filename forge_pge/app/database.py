from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from forge_pge import forge_config

# Keep the checkout configuration working when invoked outside its directory.
load_dotenv(forge_config.repo_root() / ".env")
load_dotenv()

# The engine database defaults to the bundled Docker Compose Postgres.
DATABASE_URL = forge_config.database_url()

# For SQLAlchemy 1.4/2.0, postgresql needs to use the correct dialect
if DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg2://")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
