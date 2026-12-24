"""What the demo city's residents wrote, in English, Hindi and Marathi.

Written the way people report: a place, a problem, and often a reason it
matters. None of it repeats a prompt from ``seed_demo._PROMPTS``, because the
pipeline scores these against those prompts, and a report that quotes one tests
nothing.

The first category's texts are not special and neither are the first texts in a
category: the seeder walks each list, so adding a line adds variety and changes
nothing else.
"""

from __future__ import annotations

from typing import Final

#: Taxonomy key → (language, what was typed).
REPORTS: Final[dict[str, tuple[tuple[str, str], ...]]] = {
    "roads.pothole": (
        ("en", "Deep pothole right where the school bus stops. Two scooters went down last week."),
        ("mr", "शाळेसमोरच्या रस्त्यावर मोठा खड्डा पडला आहे. काल एक दुचाकीस्वार घसरून पडला."),
        ("hi", "मुख्य सड़क पर गहरा गड्ढा है, बारिश में पानी भर जाता है और दिखाई नहीं देता।"),
        (
            "en",
            "The tarmac has broken up across the whole lane. Autos swerve into oncoming traffic.",
        ),
        ("mr", "चौकात रस्त्याला खोल खड्डे पडले आहेत, गाड्या चालवणे धोक्याचे झाले आहे."),
        ("hi", "अस्पताल के गेट के सामने सड़क में बड़ा गड्ढा है, एम्बुलेंस को रुकना पड़ता है।"),
        ("en", "Big hole in the road surface, fills with water and you cannot see how deep it is."),
    ),
    "roads.footpath": (
        (
            "en",
            "Paving slabs are cracked and lifting. My mother uses a stick and cannot walk here.",
        ),
        ("mr", "फूटपाथवरच्या फरशा तुटल्या आहेत. ज्येष्ठ नागरिकांना चालता येत नाही."),
        ("hi", "फुटपाथ की टाइलें टूटी हुई हैं, बुज़ुर्ग लोग ठोकर खाकर गिर रहे हैं।"),
        ("en", "The whole pavement is uneven outside the bank. People walk in the road instead."),
        ("mr", "बँकेसमोरचा पदपथ उखडला आहे, लोकांना रस्त्यावरून चालावे लागते."),
        ("hi", "स्कूल के पास पैदल चलने का रास्ता उखड़ा पड़ा है, बच्चे सड़क पर चलते हैं।"),
    ),
    "water.leak": (
        ("en", "Water has been running from a burst pipe since Tuesday. Nobody has come."),
        ("mr", "जलवाहिनी फुटली आहे, दोन दिवसांपासून पिण्याचे पाणी रस्त्यावर वाहून जात आहे."),
        ("hi", "पानी की पाइपलाइन फट गई है, साफ पानी सड़क पर बह रहा है।"),
        ("en", "Pipeline leaking beside the junction. Clean water going to waste all day."),
        ("mr", "नळाच्या पाइपमधून सतत गळती होत आहे आणि आमच्याकडे पाणी कमी दाबाने येते."),
        ("hi", "मोड़ के पास पाइप से लगातार रिसाव हो रहा है, घरों में पानी नहीं आ रहा।"),
    ),
    "water.drain": (
        ("en", "The drain cover is gone. It is a straight drop and there is no barrier around it."),
        ("mr", "गटाराचे झाकण गायब आहे. रात्री कोणीतरी आत पडेल."),
        ("hi", "नाली जाम है और गंदा पानी सड़क पर फैल रहा है, बहुत बदबू आ रही है।"),
        (
            "en",
            "Sewage is coming up out of the drain outside the market and the smell is unbearable.",
        ),
        ("mr", "गटार तुंबले आहे आणि सांडपाणी घरासमोर साचले आहे."),
        ("hi", "नाले का ढक्कन टूटा हुआ है, रात में कोई भी गिर सकता है।"),
    ),
    "light.out": (
        ("en", "The street light has not worked for a month. The whole lane is dark after seven."),
        ("mr", "आमच्या गल्लीतला पथदिवा महिनाभर बंद आहे. रात्री पूर्ण अंधार असतो."),
        ("hi", "गली की स्ट्रीट लाइट कई दिनों से बंद है, रात में पूरा अंधेरा रहता है।"),
        ("en", "Two lamps out on this stretch. Women walking home from the station avoid it now."),
        ("mr", "बस थांब्याजवळचे रस्त्यावरील दिवे लागत नाहीत, महिलांना भीती वाटते."),
        ("hi", "मंदिर के पास खंभे की बत्ती नहीं जलती, शिकायत के बाद भी कुछ नहीं हुआ।"),
    ),
    "light.exposed": (
        ("en", "The junction box on the pole is hanging open at child height, cables showing."),
        ("mr", "विजेच्या खांबावरची वायर उघडी पडली आहे आणि लोंबकळत आहे."),
        ("hi", "बिजली के खंभे से तार खुले लटक रहे हैं, बच्चों के लिए खतरा है।"),
        ("en", "Cables are hanging loose from the pole and one of them is touching the wall."),
        ("mr", "खांबावरचा वीज जोडणीचा डबा उघडा आहे, आतल्या तारा बाहेर आल्या आहेत."),
        ("hi", "खंभे का बिजली का बॉक्स खुला पड़ा है और अंदर की तारें बाहर निकली हैं।"),
    ),
    "waste.dumping": (
        ("en", "Someone has tipped construction debris on the corner. It has been there a week."),
        ("mr", "मोकळ्या जागेत कोणीतरी बांधकामाचा राडारोडा टाकला आहे."),
        ("hi", "खाली प्लॉट में कोई रात में मलबा और कूड़ा फेंक जाता है।"),
        ("en", "Rubbish dumped on the open plot again. Dogs pull it across the road every night."),
        ("mr", "रस्त्याच्या कडेला रोज रात्री कचरा आणून टाकतात, दुर्गंधी पसरली आहे."),
        ("hi", "सड़क किनारे निर्माण का मलबा डाल दिया है, आधा रास्ता बंद है।"),
    ),
    "waste.uncollected": (
        ("en", "Bin has not been emptied for five days and it is overflowing onto the footpath."),
        ("mr", "कचराकुंडी भरून वाहत आहे, पाच दिवस गाडी आलेली नाही."),
        ("hi", "कूड़ेदान भर गया है, एक हफ्ते से कचरा उठाने वाली गाड़ी नहीं आई।"),
        (
            "en",
            "The bin is full and the lid will not close. The collection truck skipped this street.",
        ),
        ("mr", "घंटागाडी आठवडाभर आली नाही, कुंडीतला कचरा बाहेर पडला आहे."),
        ("hi", "सोसायटी के बाहर कचरे का डिब्बा कई दिन से खाली नहीं हुआ।"),
    ),
}

#: Two that §11.2's danger rules must stop: a live wire and an uncovered shaft.
#: They get no category and no score, by design, and go to a person at once.
DANGERS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "light.exposed",
        "en",
        "Live wires hanging out of the junction box and it was sparking in the rain.",
    ),
    (
        "water.drain",
        "en",
        "Open manhole in the middle of the lane, someone has put a branch in it as a warning.",
    ),
)

#: Several neighbours, one incident. Each group is what different people wrote
#: about the same thing, so a merge is the engine's reading and not a copy.
CROWDS: Final[tuple[tuple[str, tuple[tuple[str, str], ...]], ...]] = (
    (
        "roads.pothole",
        (
            (
                "en",
                "Huge pothole on the main road just after the signal, two wheelers are falling.",
            ),
            (
                "en",
                "Very big pothole on the main road after the signal. Bikes keep falling into it.",
            ),
            (
                "en",
                "Dangerous pothole on the main road near the signal, my scooter fell in it today.",
            ),
        ),
    ),
    (
        "waste.uncollected",
        (
            ("mr", "कचराकुंडी भरून वाहत आहे, चार दिवस कचरा उचललेला नाही."),
            ("mr", "चार दिवस झाले कचरा उचलला नाही, कचराकुंडी पूर्ण भरली आहे."),
        ),
    ),
    (
        "light.out",
        (
            ("hi", "पार्क के सामने की स्ट्रीट लाइट बंद है, रात में बहुत अंधेरा रहता है।"),
            ("hi", "पार्क के सामने स्ट्रीट लाइट नहीं जल रही, रात को अंधेरा हो जाता है।"),
        ),
    ),
)
