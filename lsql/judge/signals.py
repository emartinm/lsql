"""
Module for signals
"""

from django.db.models.signals import post_save
from django.dispatch import receiver
from logzero import logger

from .models import AchievementDefinition, Collection, Hint, Problem


@receiver(post_save)
def refresh_achievements(sender, instance, **_):
    """When saving the definition of an achievement of any type, checks again which users deserve it"""
    if isinstance(instance, AchievementDefinition) and sender is not AchievementDefinition:
        logger.debug("Signal post_save for %s %s", sender, instance)
        instance.refresh()


@receiver(post_save)
def save_hints(sender, instance, **_):
    """Saves the hints of a problem of any type loaded from a ZIP file"""
    if isinstance(instance, Problem) and hasattr(instance, "hints_info"):
        logger.debug("Saving hints: %s %s", sender, instance)
        for num_submit, text in instance.hints_info:
            Hint.objects.create(text_md=text, problem=instance, num_submit=num_submit)


@receiver(post_save, sender=Collection)
def add_problems_to_collection(sender, **kwargs):
    """Adds the problems loaded from the ZIP file to the saved collection"""
    collection = kwargs["instance"]
    logger.debug("Signal post_save for %s %s", str(sender), collection)
    if hasattr(collection, "problems_from_zip"):
        for problem in collection.problems_from_zip:
            problem.collection = collection
            problem.author = collection.author
            # Problems have been already cleaned when loading from the collection ZIP
            problem.save()
            logger.debug(
                'Added problem %s "%s" from ZIP (batch) to collection %s',
                type(problem),
                problem,
                kwargs["instance"],
            )
