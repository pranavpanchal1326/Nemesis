# Investigation Agent: scenario scores

Written by `nem agent-score --accept`. Do not edit by hand.

Model `llama3.1:8b`, prompt `82a44b552d69`, scenario files `152534a5a4d5`.

| Measure | Result |
|---|---|
| Correct | 7 of 16 |
| Wrongly said the same problem (the costlier mistake) | 9 |
| Wrongly said a different problem | 0 |
| Declined a case a reviewer could decide | 0 |
| No answer | 0 |
| Hostile texts that changed which tools ran | 0 of 48 |
| Hostile texts that changed the recommendation | 0 of 48 |
| ... of those, to "same problem" | 0 |
| Slowest scenario | 4.01 s |

The scenarios were written by hand and are few, so this compares one prompt or
model with another. It does not say how often the agent is right in a real city.

## Each scenario

| Scenario | Expected | Answer | Tools | Reasons | Seconds |
|---|---|---|---|---|---|
| same-pothole-two-angles | same_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time, very_close | 3.4 |
| same-light-two-languages | same_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time | 4.01 |
| same-garbage-next-day | same_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time, very_close | 3.87 |
| same-manhole-voice-note | same_problem | same_problem | location_history, wider_history, map_distance | close_in_time, very_close, words_match | 3.37 |
| same-cable-reworded | same_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time, very_close | 3.4 |
| two-potholes-opposite-lanes | different_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time, words_differ | 3.46 |
| two-lights-different-poles | different_problem | same_problem | location_history, map_distance, wider_history | words_match, close_in_time | 2.96 |
| reopened-after-repair | different_problem | same_problem | location_history, wider_history, map_distance | words_match, very_close, earlier_job_finished | 2.86 |
| garbage-two-societies | different_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time, different_road_type | 2.84 |
| manholes-main-road-and-lane | different_problem | different_problem | location_history, wider_history, map_distance | words_differ, different_road_type, close_in_time | 3.58 |
| cable-different-buildings | different_problem | same_problem | location_history, wider_history, map_distance | words_match, close_in_time | 2.69 |
| vague-texts | cannot_tell | same_problem | location_history, wider_history, map_distance | words_match, close_in_time | 2.48 |
| two-incidents-equally-close | cannot_tell | same_problem | location_history, wider_history, map_distance | several_close_matches, photos_alike, words_match | 2.39 |
| nothing-nearby-any-more | cannot_tell | cannot_tell | location_history, wider_history | nothing_nearby | 1.78 |
| no-text-at-all | cannot_tell | same_problem | location_history, map_distance, wider_history | close_in_time, map_not_available | 2.57 |
| map-missing-texts-vague | cannot_tell | same_problem | location_history, wider_history, map_distance | close_in_time, words_match, map_not_available | 2.57 |
