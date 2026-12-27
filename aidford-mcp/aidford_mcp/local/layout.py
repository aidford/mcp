"""Folder and column names of the local notes.

New data folders use English names. A data folder that already has the older Russian
layout keeps it, so existing notes and cards stay where they are.
"""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path

@dataclass(frozen=True)
class Layout:
    projects: str
    knowledge: str
    cards: str
    state: str
    decisions: str
    handoff_title: str
    queue: str
    done: tuple[str,...]
    archive: str
    def project(self, name): return f"{self.projects}/{name}/"
    def folder(self, name): return f"{self.projects}/{name}/{self.cards}/"

ENGLISH=Layout("Projects","Knowledge","Cards","State.md","Decisions.md","# Handoffs\n","Queue",("Done",),"Archive")
RUSSIAN=Layout("Проекты","Знания","Задачи","Состояние.md","Решения.md","# Передачи\n","Очередь",("Готово","Сделано"),"Архив")

def detect(root):
    return RUSSIAN if (Path(root)/RUSSIAN.projects).is_dir() else ENGLISH
