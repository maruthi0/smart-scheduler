"""Demo data for development and the sprint demonstration video."""
from flask import current_app

from .models import COORDINATOR, INSTRUCTOR, Course, User, db
from . import services


def seed_demo():
    if current_app.config["SESSION_COOKIE_SECURE"]:
        raise SystemExit("Demo data has known passwords, so it is not allowed on a deployed site.")
    if User.query.first():
        raise SystemExit("Database is not empty; delete instance/scheduler.db first.")
    password = current_app.config["DEMO_PASSWORD"]

    services.register_user("coord", password, COORDINATOR, "Dr. Rivera (Coordinator)")
    smith = services.register_user("smith", password, INSTRUCTOR, "Dr. Smith")
    jones = services.register_user("jones", password, INSTRUCTOR, "Dr. Jones")
    lee = services.register_user("lee", password, INSTRUCTOR, "Dr. Lee")
    patel = services.register_user("patel", password, INSTRUCTOR, "Dr. Patel")
    nguyen = services.register_user("nguyen", password, INSTRUCTOR, "Dr. Nguyen")
    brown = services.register_user("brown", password, INSTRUCTOR, "Dr. Brown")

    # Real UMKC buildings; room numbers and capacities are illustrative.
    for name, capacity, kind in [
        ("Haag 201 Theater", 200, "theater"),
        ("Flarsheim 501", 120, "lecture_hall"),
        ("Flarsheim 310", 80, "lecture_hall"),
        ("Flarsheim 312", 60, "lecture_hall"),
        ("Royall 105", 30, "small_room"),
        ("Royall 111", 45, "small_room"),
        ("Flarsheim 460 Computer Lab", 40, "lab"),
        ("Flarsheim 462 Computer Lab", 35, "lab"),
    ]:
        services.create_room(name, capacity, kind)

    # Codes and titles from the UMKC 2025-2026 graduate catalog; enrollments are illustrative.
    courses = {}
    for code, title, enrollment, lectures, labs, teacher in [
        ("COMP-SCI 5551", "Advanced Software Engineering", 120, 3, 0, smith),
        ("COMP-SCI 5565", "Introduction to Machine Learning", 150, 3, 0, lee),
        ("COMP-SCI 5567", "Deep Learning", 90, 3, 0, lee),
        ("COMP-SCI 5592", "Design and Analysis of Algorithms", 75, 3, 0, jones),
        ("COMP-SCI 5525", "Cloud Computing", 60, 3, 0, patel),
        ("COMP-SCI 5540", "Principles of Big Data Management", 70, 3, 0, patel),
        ("COMP-SCI 5572", "Mobile Computing", 35, 2, 2, smith),
        ("COMP-SCI 5573", "Information Security and Assurance", 45, 3, 0, nguyen),
        ("COMP-SCI 5563", "Natural Language Processing", 55, 3, 0, brown),
        ("COMP-SCI 5530", "Principles of Data Science", 80, 3, 0, brown),
        ("COMP-SCI 5538", "Generative AI & Large Language Models", 110, 3, 0, lee),
        ("COMP-SCI 5531", "Advanced Operating Systems", 40, 3, 0, jones),
        ("COMP-SCI 5558", "Software Testing and Verification", 50, 3, 0, smith),
        ("COMP-SCI 5570", "Architecture of Database Management Systems", 40, 2, 1, nguyen),
        ("COMP-SCI 5582", "Computer Vision", 65, 3, 0, brown),
    ]:
        courses[code] = services.create_course(code, title, enrollment, lectures, labs,
                                               teacher.id)

    services.add_no_overlap(courses["COMP-SCI 5551"].id, courses["COMP-SCI 5592"].id)
    services.add_no_overlap(courses["COMP-SCI 5565"].id, courses["COMP-SCI 5567"].id)
    services.add_no_overlap(courses["COMP-SCI 5530"].id, courses["COMP-SCI 5540"].id)

    services.save_preference(smith, courses["COMP-SCI 5551"].id, {
        "midterms": 1, "final_exam": "on",
        "venue_type": "lecture_hall", "preferred_days": [0, 2, 4],
        "preferred_period": "morning"})
    services.save_preference(lee, courses["COMP-SCI 5565"].id, {
        "midterms": 2, "final_exam": "on",
        "venue_type": "theater", "preferred_days": [1, 3], "preferred_period": "afternoon"})
    db.session.commit()
    return Course.query.count()
