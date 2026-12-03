"""Build the local profile from the numbered sections of my_background.txt."""

import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


ROOT = Path(__file__).resolve().parents[1]
SECTION = re.compile(r"^=+\n(\d+)\. [^\n]+\n=+\s*$", re.MULTILINE)
LIST_SEPARATOR = re.compile(r",\s*(?![^()]*\))")


def split_list(text: str) -> list[str]:
    return [item.strip() for item in LIST_SEPARATOR.split(text) if item.strip()]


def parse_profile(text: str) -> dict:
    parts = SECTION.split(text)
    sections = {int(number): body.strip() for number, body in zip(parts[1::2], parts[2::2])}
    if not set(range(1, 7)).issubset(sections):
        raise ValueError("Expected numbered sections 1 through 6 in my_background.txt.")

    contact_fields = dict(line.split(": ", 1) for line in sections[1].splitlines() if ": " in line)
    contact = {
        "name": contact_fields["Full Name"],
        "location": contact_fields["Location"],
        "phone": contact_fields["Phone"],
        "email": contact_fields["Primary Resume Email"],
        "gmail_account_email": contact_fields["Secondary / Gmail Account Email"],
        "links": {"linkedin": contact_fields["LinkedIn"], "github": contact_fields["GitHub"]},
    }
    languages = []
    for item in split_list(contact_fields["Languages"]):
        match = re.fullmatch(r"(.+?)\s+\(([^()]+)\)", item)
        if not match:
            raise ValueError(f"Could not read language entry {item!r}.")
        languages.append({"language": match[1], "proficiency": match[2]})

    education_text, certification_text = sections[3].split("Certifications:", 1)
    education = []
    for index, block in enumerate(education_text.removeprefix("Education:").strip().split("\n\n"), 1):
        title, school_and_dates, *details = [line.strip() for line in block.splitlines()]
        school, dates = school_and_dates.rsplit(" | ", 1)
        education.append({
            "id": f"education-{index}",
            "degree": title.removeprefix("- "),
            "institution": school,
            "dates": dates,
            "details": [line.removeprefix("Relevant Coursework: ") for line in details],
        })
    certifications = []
    for line in certification_text.strip().splitlines():
        name, date = line.removeprefix("- ").rsplit(" | ", 1)
        certifications.append({"name": name, "date": date})

    skills = {}
    for block in sections[4].split("\n\n"):
        category, items = block.strip().split(":\n", 1)
        skills[category] = split_list(items)

    experience = []
    for index, block in enumerate(sections[5].split("\n\n"), 1):
        heading, *bullets = block.splitlines()
        role, organization, dates = heading.split(" | ")
        experience.append({
            "id": f"experience-{index}",
            "role": role,
            "organization": organization,
            "dates": dates,
            "bullets": [line.strip().removeprefix("- ") for line in bullets],
        })

    projects = []
    for block in sections[6].split("\n\n"):
        heading, stack, *bullets = [line.strip() for line in block.splitlines()]
        number, title = heading.split(". ", 1)
        projects.append({
            "id": f"project-{number}",
            "title": title,
            "skills": split_list(stack.removeprefix("Stack: ")),
            "bullets": [line.removeprefix("- ") for line in bullets],
        })

    return {
        "contact": contact,
        "education": education,
        "certifications": certifications,
        "skills": skills,
        "experience": experience,
        "projects": projects,
        "languages": languages,
    }


def build_profile(source: Path, destination: Path) -> None:
    profile = parse_profile(source.read_text(encoding="utf-8-sig"))
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as file:
        temporary_path = Path(file.name)
        try:
            json.dump(profile, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.close()
            # Publish the complete file without overwriting an edited profile.
            os.link(temporary_path, destination)
        finally:
            temporary_path.unlink()


if __name__ == "__main__":
    try:
        build_profile(ROOT / "my_background.txt", ROOT / "profile.json")
    except FileExistsError:
        raise SystemExit("profile.json already exists. Move it aside before regenerating it.")
    except (OSError, KeyError, ValueError) as error:
        raise SystemExit(f"Could not build profile.json: {error}") from error
    print("Created profile.json. Review its details before using it for applications.")
