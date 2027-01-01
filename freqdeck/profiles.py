import uuid
from pathlib import Path

from pydantic import BaseModel, Field

from .settings import Settings
from .storage import read_config, write_config


PROFILE_LIMIT = 5
PROFILE_NAME_LIMIT = 40


class Profile(BaseModel):
    name: str
    settings: Settings = Field(default_factory=Settings)


class Profiles(BaseModel):
    active: str = "default"
    entries: dict[str, Profile] = Field(
        default_factory=lambda: {"default": Profile(name="Default")}
    )

    def create(self, name: str) -> None:
        if len(self.entries) >= PROFILE_LIMIT:
            raise ValueError("FreqDeck Pro supports up to five profiles.")
        name = name.strip()
        if not name or len(name) > PROFILE_NAME_LIMIT or not name.isprintable():
            raise ValueError(f"Enter a printable name of 1 to {PROFILE_NAME_LIMIT} characters.")
        if any(entry.name.casefold() == name.casefold() for entry in self.entries.values()):
            raise ValueError("A profile with that name already exists.")
        self.entries[uuid.uuid4().hex] = Profile(name=name)

    def select(self, profile_id: str) -> Settings | None:
        if profile_id == self.active:
            return None
        profile = self.find(profile_id)
        self.active = profile_id
        if profile.settings.revision:
            profile.settings = profile.settings.model_copy(update={"revision": uuid.uuid4().hex})
        return profile.settings

    def delete(self, profile_id: str) -> None:
        self.find(profile_id)
        if profile_id == self.active:
            raise ValueError("Switch to a different profile before deleting this one.")
        del self.entries[profile_id]

    def find(self, profile_id: str) -> Profile:
        if profile_id not in self.entries:
            raise ValueError("That profile does not exist.")
        return self.entries[profile_id]


class ProfileStore:
    def __init__(self, path: Path, key: str):
        self.path = path
        self.key = key

    def load(self) -> Profiles:
        return Profiles.model_validate(read_config(self.path, self.key) or {})

    def save(self, profiles: Profiles) -> None:
        write_config(self.path, self.key, profiles.model_dump(mode="json"))
