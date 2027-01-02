"""
Notification hassle scorer.

Computes hassle scores from parsed notification rules.
"""

import logging
from typing import List, Optional, Dict, Any
from pathlib import Path
import sqlite3

from .models import (
    NotificationRule,
    NotificationType,
    ParsedNotificationRules,
    HassleScore,
    HassleLevel,
)
from .parser import NotificationParser

logger = logging.getLogger(__name__)


class NotificationScorer:
    """
    Score notification hassle from parsed rules.
    
    Also handles loading data from airports.db and writing to the GA persona database.
    """
    
    # Standard field IDs
    STD_FIELD_CUSTOMS = 302  # Customs and immigration
    
    def __init__(
        self,
        parser: Optional[NotificationParser] = None,
        use_llm_fallback: bool = False,
        llm_model: Optional[str] = None,
        llm_api_key: Optional[str] = None,
    ):
        """
        Initialize scorer.
        
        Args:
            parser: NotificationParser instance (creates default if not provided)
            use_llm_fallback: Whether to use LLM for complex cases
            llm_model: Claude model to use for LLM extraction (default: from config)
            llm_api_key: Anthropic API key (defaults to ANTHROPIC_API_KEY env var)
        """
        self.parser = parser or NotificationParser(
            use_llm_fallback=use_llm_fallback,
            llm_model=llm_model,
            llm_api_key=llm_api_key,
        )
    
    def score_from_text(self, icao: str, text: str) -> HassleScore:
        """
        Parse and score notification text.
        
        Args:
            icao: Airport ICAO code
            text: Raw AIP customs/immigration text
            
        Returns:
            HassleScore with computed score
        """
        parsed = self.parser.parse(icao, text)
        return HassleScore.from_parsed_rules(parsed)
    
    def score_from_parsed(self, parsed: ParsedNotificationRules) -> HassleScore:
        """
        Score from already-parsed rules.
        
        Args:
            parsed: ParsedNotificationRules
            
        Returns:
            HassleScore
        """
        return HassleScore.from_parsed_rules(parsed)
    
    def load_and_score_from_airports_db(
        self,
        airports_db_path: Path,
        icaos: Optional[List[str]] = None,
        return_parsed: bool = False,
    ) -> Dict[str, HassleScore]:
        """
        Load notification text from airports.db and score all airports.
        
        Args:
            airports_db_path: Path to airports.db
            icaos: Optional list of ICAOs to process (all if None)
            return_parsed: If True, returns (scores, parsed_rules) tuple
            
        Returns:
            Dict mapping ICAO -> HassleScore
            If return_parsed=True: Tuple of (scores_dict, parsed_rules_dict)
        """
        if not airports_db_path.exists():
            raise FileNotFoundError(f"Airports database not found: {airports_db_path}")
        
        conn = sqlite3.connect(airports_db_path)
        conn.row_factory = sqlite3.Row
        
        try:
            query = """
                SELECT airport_icao, value 
                FROM aip_entries 
                WHERE std_field_id = ? AND value IS NOT NULL AND LENGTH(value) >= 3
            """
            params = [self.STD_FIELD_CUSTOMS]
            
            if icaos:
                placeholders = ",".join("?" * len(icaos))
                query += f" AND airport_icao IN ({placeholders})"
                params.extend([i.upper() for i in icaos])
            
            cursor = conn.execute(query, params)
            
            scores = {}
            parsed_rules = {}
            for row in cursor:
                icao = row["airport_icao"]
                text = row["value"]
                
                try:
                    parsed = self.parser.parse(icao, text)
                    score = HassleScore.from_parsed_rules(parsed)
                    scores[icao] = score
                    parsed_rules[icao] = parsed
                except Exception as e:
                    logger.warning(f"Failed to score {icao}: {e}")
            
            logger.info(f"Scored {len(scores)} airports from airports.db")
            
            if return_parsed:
                return scores, parsed_rules
            return scores
            
        finally:
            conn.close()
    
    def write_to_ga_meta(
        self,
        ga_meta_db_path: Path,
        scores: Dict[str, HassleScore],
        parsed_rules: Optional[Dict[str, ParsedNotificationRules]] = None,
    ) -> int:
        """
        Write scores and rules to the GA persona database.
        
        Args:
            ga_meta_db_path: Path to GA persona database
            scores: Dict mapping ICAO -> HassleScore
            parsed_rules: Optional dict of parsed rules to also store
            
        Returns:
            Number of airports updated
        """
        conn = sqlite3.connect(ga_meta_db_path)
        
        try:
            # Update notification_hassle_score in ga_airfield_stats
            updated = 0
            for icao, score in scores.items():
                # Update existing row or skip if airport not in stats
                cursor = conn.execute(
                    """
                    UPDATE ga_airfield_stats 
                    SET notification_hassle_score = ?
                    WHERE icao = ?
                    """,
                    (score.score, icao)
                )
                if cursor.rowcount > 0:
                    updated += 1
            
            # Write to ga_aip_rule_summary
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()
            
            for icao, score in scores.items():
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ga_aip_rule_summary
                    (icao, notification_summary, hassle_level, notification_score, last_updated_utc)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (icao, score.summary, score.level.value, score.score, now)
                )
            
            # Note: Detailed rules are no longer written to ga_persona.db
            # Notification data is now stored in ga_notifications.db (separate database)
            # The parsed_rules parameter is kept for backward compatibility but ignored.

            conn.commit()
            logger.info(f"Updated {updated} airports in GA persona database")
            return updated
            
        finally:
            conn.close()
    
    # DEPRECATED: This method used to write to ga_notification_requirements in ga_persona.db
    # Notification data is now stored in ga_notifications.db with a different schema.
    # This method is kept for reference but should not be used.
    # See NotificationService for the current notification data access pattern.

