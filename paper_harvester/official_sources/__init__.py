"""Official-source downloaders for special DOI families."""
from .dispatch import SSRNSeleniumSession, official_source_for_doi, try_official_source

__all__ = ["SSRNSeleniumSession", "official_source_for_doi", "try_official_source"]
