from pydantic import BaseModel, Field


class Character(BaseModel):
    id: str
    name: str
    age: int
    appearance: str
    personality: list[str]
    default_clothing: str
    voice_description: str

class Location(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=600)
    visual_details: list[str] = Field(min_length=3, max_length=6)

class Story(BaseModel):
    title: str
    premise: str
    genre: list[str]
    visual_style: str
    tone: str
    duration_minutes: int
    plot_summary: str


class Scene(BaseModel):
    id: str
    title: str
    purpose: str
    summary: str
    location_id: str
    character_ids: list[str]
    estimated_duration_seconds: int


class SceneList(BaseModel):
    scenes: list[Scene]


class DialogueLine(BaseModel):
    character_id: str
    text: str
    emotion: str


class Shot(BaseModel):
    id: str
    scene_id: str
    sequence: int
    duration_seconds: int
    camera: str
    action: str
    emotion: str
    visual_prompt: str
    motion_prompt: str
    dialogue: list[DialogueLine] = Field(default_factory=list)
    sound_effects: list[str] = Field(default_factory=list)


class ShotList(BaseModel):
    shots: list[Shot]
