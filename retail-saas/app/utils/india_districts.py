"""
Official and comprehensive Indian District master dataset and validator.
Covers all 28 Indian States and 8 Union Territories (36 total).
Aligned with the Local Government Directory (LGD), Government of India,
and country-state-city administrative databases.
"""

from typing import Optional
import re

INDIAN_DISTRICTS: dict[str, list[str]] = {
    "Andaman and Nicobar Islands": [
        "Nicobar", "North and Middle Andaman", "South Andaman"
    ],
    "Andhra Pradesh": [
        "Alluri Sitharama Raju", "Anakapalli", "Ananthapuramu", "Annamayya", "Bapatla",
        "Chittoor", "Dr. B.R. Ambedkar Konaseema", "East Godavari", "Eluru", "Guntur",
        "Kakinada", "Krishna", "Kurnool", "Nandyal", "NTR", "Palnadu",
        "Parvathipuram Manyam", "Prakasam", "Sri Potti Sriramulu Nellore", "Sri Sathya Sai",
        "Srikakulam", "Tirupati", "Visakhapatnam", "Vizianagaram", "West Godavari", "YSR Kadapa"
    ],
    "Arunachal Pradesh": [
        "Anjaw", "Changlang", "Dibang Valley", "East Kameng", "East Siang",
        "Itanagar Capital Complex", "Kamle", "Kra Daadi", "Kurung Kumey", "Leparada",
        "Lohit", "Longding", "Lower Dibang Valley", "Lower Siang", "Lower Subansiri",
        "Namsai", "Pakke Kessang", "Papum Pare", "Shi Yomi", "Siang",
        "Tawang", "Tirap", "Upper Siang", "Upper Subansiri", "West Kameng", "West Siang"
    ],
    "Assam": [
        "Bajali", "Baksa", "Barpeta", "Biswanath", "Bongaigaon",
        "Cachar", "Charaideo", "Chirang", "Darrang", "Dhemaji",
        "Dhubri", "Dibrugarh", "Dima Hasao", "Goalpara", "Golaghat",
        "Hailakandi", "Hojai", "Jorhat", "Kamrup", "Kamrup Metropolitan",
        "Karbi Anglong", "Karimganj", "Kokrajhar", "Lakhimpur", "Majuli",
        "Morigaon", "Nagaon", "Nalbari", "Sivasagar", "Sonitpur",
        "South Salmara-Mankachar", "Tamulpur", "Tinsukia", "Udalguri", "West Karbi Anglong"
    ],
    "Bihar": [
        "Araria", "Arwal", "Aurangabad", "Banka", "Begusarai",
        "Bhagalpur", "Bhojpur", "Buxar", "Darbhanga", "East Champaran",
        "Gaya", "Gopalganj", "Jamui", "Jehanabad", "Kaimur",
        "Katihar", "Khagaria", "Kishanganj", "Lakhisarai", "Madhepura",
        "Madhubani", "Munger", "Muzaffarpur", "Nalanda", "Nawada",
        "Patna", "Purnia", "Rohtas", "Saharsa", "Samastipur",
        "Saran", "Sheikhpura", "Sheohar", "Sitamarhi", "Siwan",
        "Supaul", "Vaishali", "West Champaran"
    ],
    "Chandigarh": [
        "Chandigarh"
    ],
    "Chhattisgarh": [
        "Balod", "Baloda Bazar", "Balrampur", "Bastar", "Bemetara",
        "Bijapur", "Bilaspur", "Dantewada", "Dhamtari", "Durg",
        "Gariaband", "Gaurela-Pendra-Marwahi", "Janjgir-Champa", "Jashpur", "Kabirdham",
        "Kanker", "Khairagarh-Chhuikhadan-Gandai", "Kondagaon", "Korba", "Koriya",
        "Mahasamund", "Manendragarh-Chirmiri-Bharatpur", "Mohla-Manpur-Ambagarh Chowki", "Mungeli", "Narayanpur",
        "Raigarh", "Raipur", "Rajnandgaon", "Sakti", "Sarangarh-Bilaigarh",
        "Sukma", "Surajpur", "Surguja"
    ],
    "Dadra and Nagar Haveli and Daman and Diu": [
        "Dadra and Nagar Haveli", "Daman", "Diu"
    ],
    "Delhi": [
        "Central Delhi", "East Delhi", "New Delhi", "North Delhi", "North East Delhi",
        "North West Delhi", "Shahdara", "South Delhi", "South East Delhi", "South West Delhi",
        "West Delhi"
    ],
    "Goa": [
        "North Goa", "South Goa"
    ],
    "Gujarat": [
        "Ahmedabad", "Amreli", "Anand", "Aravalli", "Banaskantha",
        "Bharuch", "Bhavnagar", "Botad", "Chhota Udaipur", "Dahod",
        "Dang", "Devbhoomi Dwarka", "Gandhinagar", "Gir Somnath", "Jamnagar",
        "Junagadh", "Kheda", "Kutch", "Mahisagar", "Mehsana",
        "Morbi", "Narmada", "Navsari", "Panchmahal", "Patan",
        "Porbandar", "Rajkot", "Sabarkantha", "Surat", "Surendranagar",
        "Tapi", "Vadodara", "Valsad"
    ],
    "Haryana": [
        "Ambala", "Bhiwani", "Charkhi Dadri", "Faridabad", "Fatehabad",
        "Gurugram", "Hisar", "Jhajjar", "Jind", "Kaithal",
        "Karnal", "Kurukshetra", "Mahendragarh", "Nuh", "Palwal",
        "Panchkula", "Panipat", "Rewari", "Rohtak", "Sirsa",
        "Sonipat", "Yamunanagar"
    ],
    "Himachal Pradesh": [
        "Bilaspur", "Chamba", "Hamirpur", "Kangra", "Kinnaur",
        "Kullu", "Lahaul and Spiti", "Mandi", "Shimla", "Sirmaur",
        "Solan", "Una"
    ],
    "Jammu and Kashmir": [
        "Anantnag", "Bandipora", "Baramulla", "Budgam", "Doda",
        "Ganderbal", "Jammu", "Kathua", "Kishtwar", "Kulgam",
        "Kupwara", "Poonch", "Pulwama", "Rajouri", "Ramban",
        "Reasi", "Samba", "Shopian", "Srinagar", "Udhampur"
    ],
    "Jharkhand": [
        "Bokaro", "Chatra", "Deoghar", "Dhanbad", "Dumka",
        "East Singhbhum", "Garhwa", "Giridih", "Godda", "Gumla",
        "Hazaribagh", "Jamtara", "Khunti", "Koderma", "Latehar",
        "Lohardaga", "Pakur", "Palamu", "Ramgarh", "Ranchi",
        "Sahebganj", "Seraikela Kharsawan", "Simdega", "West Singhbhum"
    ],
    "Karnataka": [
        "Bagalkot", "Ballari", "Belagavi", "Bengaluru Rural", "Bengaluru Urban",
        "Bidar", "Chamarajanagar", "Chikkaballapur", "Chikkamagaluru", "Chitradurga",
        "Dakshina Kannada", "Davanagere", "Dharwad", "Gadag", "Hassan",
        "Haveri", "Kalaburagi", "Kodagu", "Kolar", "Koppal",
        "Mandya", "Mysuru", "Raichur", "Ramanagara", "Shivamogga",
        "Tumakuru", "Udupi", "Uttara Kannada", "Vijayanagara", "Vijayapura",
        "Yadgir"
    ],
    "Kerala": [
        "Alappuzha", "Ernakulam", "Idukki", "Kannur", "Kasaragod",
        "Kollam", "Kottayam", "Kozhikode", "Malappuram", "Palakkad",
        "Pathanamthitta", "Thiruvananthapuram", "Thrissur", "Wayanad"
    ],
    "Ladakh": [
        "Kargil", "Leh"
    ],
    "Lakshadweep": [
        "Lakshadweep"
    ],
    "Madhya Pradesh": [
        "Agar Malwa", "Alirajpur", "Anuppur", "Ashoknagar", "Balaghat",
        "Barwani", "Betul", "Bhind", "Bhopal", "Burhanpur",
        "Chhatarpur", "Chhindwara", "Damoh", "Datia", "Dewas",
        "Dhar", "Dindori", "Guna", "Gwalior", "Harda",
        "Hoshangabad (Narmadapuram)", "Indore", "Jabalpur", "Jhabua", "Katni",
        "Khandwa", "Khargone", "Maihar", "Mandla", "Mandsaur",
        "Mauganj", "Morena", "Narsinghpur", "Neemuch", "Niwari",
        "Pandhurna", "Panna", "Raisen", "Rajgarh", "Ratlam",
        "Rewa", "Sagar", "Satna", "Sehore", "Seoni",
        "Shahdol", "Shajapur", "Sheopur", "Shivpuri", "Sidhi",
        "Singrauli", "Tikamgarh", "Ujjain", "Umaria", "Vidisha"
    ],
    "Maharashtra": [
        "Ahmednagar (Ahilyanagar)", "Akola", "Amravati", "Beed", "Bhandara",
        "Buldhana", "Chandrapur", "Chhatrapati Sambhajinagar (Aurangabad)", "Dharashiv (Osmanabad)", "Dhule",
        "Gadchiroli", "Gondia", "Hingoli", "Jalgaon", "Jalna",
        "Kolhapur", "Latur", "Mumbai City", "Mumbai Suburban", "Nagpur",
        "Nanded", "Nandurbar", "Nashik", "Palghar", "Parbhani",
        "Pune", "Raigad", "Ratnagiri", "Sangli", "Satara",
        "Sindhudurg", "Solapur", "Thane", "Wardha", "Washim",
        "Yavatmal"
    ],
    "Manipur": [
        "Bishnupur", "Chandel", "Churachandpur", "Imphal East", "Imphal West",
        "Jiribam", "Kakching", "Kamjong", "Kangpokpi", "Noney",
        "Pherzawl", "Senapati", "Tamenglong", "Tengnoupal", "Thoubal",
        "Ukhrul"
    ],
    "Meghalaya": [
        "East Garo Hills", "East Jaintia Hills", "East Khasi Hills", "Eastern West Khasi Hills", "North Garo Hills",
        "Ri Bhoi", "South Garo Hills", "South West Garo Hills", "South West Khasi Hills", "West Garo Hills",
        "West Jaintia Hills", "West Khasi Hills"
    ],
    "Mizoram": [
        "Aizawl", "Champhai", "Hnahthial", "Khawzawl", "Kolasib",
        "Lawngtlai", "Lunglei", "Mamit", "Saiha", "Saitual",
        "Serchhip"
    ],
    "Nagaland": [
        "Chumoukedima", "Dimapur", "Kiphire", "Kohima", "Longleng",
        "Mokokchung", "Mon", "Niuland", "Noklak", "Peren",
        "Phek", "Shamator", "Tseminyu", "Tuensang", "Wokha",
        "Zunheboto"
    ],
    "Odisha": [
        "Angul", "Balangir", "Balasore", "Bargarh", "Bhadrak",
        "Boudh", "Cuttack", "Deogarh", "Dhenkanal", "Gajapati",
        "Ganjam", "Jagatsinghpur", "Jajpur", "Jharsuguda", "Kalahandi",
        "Kandhamal", "Kendrapara", "Kendujhar", "Khordha", "Koraput",
        "Malkangiri", "Mayurbhanj", "Nabarangpur", "Nayagarh", "Nuapada",
        "Puri", "Rayagada", "Sambalpur", "Subarnapur", "Sundargarh"
    ],
    "Puducherry": [
        "Karaikal", "Mahe", "Puducherry", "Yanam"
    ],
    "Punjab": [
        "Amritsar", "Barnala", "Bathinda", "Faridkot", "Fatehgarh Sahib",
        "Fazilka", "Ferozepur", "Gurdaspur", "Hoshiarpur", "Jalandhar",
        "Kapurthala", "Ludhiana", "Malerkotla", "Mansa", "Moga",
        "Muktsar", "Pathankot", "Patiala", "Rupnagar", "Sahibzada Ajit Singh Nagar (Mohali)",
        "Sangrur", "Shahid Bhagat Singh Nagar (Nawanshahr)", "Tarn Taran"
    ],
    "Rajasthan": [
        "Ajmer", "Alwar", "Anupgarh", "Balotra", "Banswara",
        "Baran", "Barmer", "Beawar", "Bharatpur", "Bhilwara",
        "Bikaner", "Bundi", "Chittorgarh", "Churu", "Dausa",
        "Deeg", "Dholpur", "Didwana-Kuchaman", "Dudu", "Dungarpur",
        "Ganganagar", "Gangapur City", "Hanumangarh", "Hindaun", "Jaipur",
        "Jaipur Rural", "Jaisalmer", "Jalore", "Jhalawar", "Jhunjhunu",
        "Jodhpur", "Jodhpur Rural", "Karauli", "Kekri", "Khairthal-Tijara",
        "Kota", "Kotputli-Behror", "Nagaur", "Neem Ka Thana", "Pali",
        "Phalodi", "Pratapgarh", "Rajsamand", "Salumbar", "Sanchore",
        "Sawai Madhopur", "Shahpura", "Sikar", "Sirohi", "Tonk",
        "Udaipur"
    ],
    "Sikkim": [
        "Gangtok", "Gyalshing", "Mangan", "Namchi", "Pakyong",
        "Soreng"
    ],
    "Tamil Nadu": [
        "Ariyalur", "Chengalpattu", "Chennai", "Coimbatore", "Cuddalore",
        "Dharmapuri", "Dindigul", "Erode", "Kallakurichi", "Kanchipuram",
        "Kanyakumari", "Karur", "Krishnagiri", "Madurai", "Mayiladuthurai",
        "Nagapattinam", "Namakkal", "Nilgiris", "Perambalur", "Pudukkottai",
        "Ramanathapuram", "Ranipet", "Salem", "Sivaganga", "Tenkasi",
        "Thanjavur", "Theni", "Thoothukudi", "Tiruchirappalli", "Tirunelveli",
        "Tirupathur", "Tiruppur", "Tiruvallur", "Tiruvannamalai", "Tiruvarur",
        "Vellore", "Viluppuram", "Virudhunagar"
    ],
    "Telangana": [
        "Adilabad", "Bhadradri Kothagudem", "Hanamkonda", "Hyderabad", "Jagtial",
        "Jangaon", "Jayashankar Bhupalpally", "Jogulamba Gadwal", "Kamareddy", "Karimnagar",
        "Khammam", "Kumuram Bheem Asifabad", "Mahabubabad", "Mahabubnagar", "Mancherial",
        "Medak", "Medchal-Malkajgiri", "Mulugu", "Nagarkurnool", "Nalgonda",
        "Narayanpet", "Nirmal", "Nizamabad", "Peddapalli", "Rajanna Sircilla",
        "Ranga Reddy", "Sangareddy", "Siddipet", "Suryapet", "Vikarabad",
        "Wanaparthy", "Warangal", "Yadadri Bhuvanagiri"
    ],
    "Tripura": [
        "Dhalai", "Gomati", "Khowai", "North Tripura", "Sepahijala",
        "South Tripura", "Unakoti", "West Tripura"
    ],
    "Uttar Pradesh": [
        "Agra", "Aligarh", "Ambedkar Nagar", "Amethi", "Amroha",
        "Auraiya", "Ayodhya", "Azamgarh", "Baghpat", "Bahraich",
        "Ballia", "Balrampur", "Banda", "Barabanki", "Bareilly",
        "Basti", "Bhadohi", "Bijnor", "Budaun", "Bulandshahr",
        "Chandauli", "Chitrakoot", "Deoria", "Etah", "Etawah",
        "Farrukhabad", "Fatehpur", "Firozabad", "Gautam Buddha Nagar", "Ghaziabad",
        "Ghazipur", "Gonda", "Gorakhpur", "Hamirpur", "Hapur",
        "Hardoi", "Hathras", "Jalaun", "Jaunpur", "Jhansi",
        "Kannauj", "Kanpur Dehat", "Kanpur Nagar", "Kasganj", "Kaushambi",
        "Kheri", "Kushinagar", "Lalitpur", "Lucknow", "Maharajganj",
        "Mahoba", "Mainpuri", "Mathura", "Mau", "Meerut",
        "Mirzapur", "Moradabad", "Muzaffarnagar", "Pilibhit", "Pratapgarh",
        "Prayagraj", "Raebareli", "Rampur", "Saharanpur", "Sambhal",
        "Sant Kabir Nagar", "Shahjahanpur", "Shamli", "Shrawasti", "Siddharthnagar",
        "Sitapur", "Sonbhadra", "Sultanpur", "Unnao", "Varanasi"
    ],
    "Uttarakhand": [
        "Almora", "Bageshwar", "Chamoli", "Champawat", "Dehradun",
        "Haridwar", "Nainital", "Pauri Garhwal", "Pithoragarh", "Rudraprayag",
        "Tehri Garhwal", "Udham Singh Nagar", "Uttarkashi"
    ],
    "West Bengal": [
        "Alipurduar", "Bankura", "Birbhum", "Cooch Behar", "Dakshin Dinajpur",
        "Darjeeling", "Hooghly", "Howrah", "Jalpaiguri", "Jhargram",
        "Kalimpong", "Kolkata", "Malda", "Murshidabad", "Nadia",
        "North 24 Parganas", "Paschim Bardhaman", "Paschim Medinipur", "Purba Bardhaman", "Purba Medinipur",
        "Purulia", "South 24 Parganas", "Uttar Dinajpur"
    ]
}

# Common commercial/administrative aliases mapped to canonical name in that state
COMMON_DISTRICT_ALIASES: dict[str, dict[str, str]] = {
    "Maharashtra": {
        "mumbai": "Mumbai City",
        "bombay": "Mumbai City",
        "navi mumbai": "Thane",
        "aurangabad": "Chhatrapati Sambhajinagar (Aurangabad)",
        "chhatrapati sambhajinagar": "Chhatrapati Sambhajinagar (Aurangabad)",
        "osmanabad": "Dharashiv (Osmanabad)",
        "dharashiv": "Dharashiv (Osmanabad)",
        "ahmednagar": "Ahmednagar (Ahilyanagar)",
        "ahilyanagar": "Ahmednagar (Ahilyanagar)",
    },
    "Karnataka": {
        "bangalore": "Bengaluru Urban",
        "bangalore urban": "Bengaluru Urban",
        "bangalore rural": "Bengaluru Rural",
        "bengaluru": "Bengaluru Urban",
        "mysore": "Mysuru",
        "belgaum": "Belagavi",
        "bellary": "Ballari",
        "gulbarga": "Kalaburagi",
        "shimoga": "Shivamogga",
        "tumkur": "Tumakuru",
        "bijapur": "Vijayapura",
        "hubli": "Dharwad",
        "mangalore": "Dakshina Kannada",
    },
    "Punjab": {
        "mohali": "Sahibzada Ajit Singh Nagar (Mohali)",
        "sas nagar": "Sahibzada Ajit Singh Nagar (Mohali)",
        "sahibzada ajit singh nagar": "Sahibzada Ajit Singh Nagar (Mohali)",
        "nawanshahr": "Shahid Bhagat Singh Nagar (Nawanshahr)",
        "shahid bhagat singh nagar": "Shahid Bhagat Singh Nagar (Nawanshahr)",
    },
    "Uttar Pradesh": {
        "allahabad": "Prayagraj",
        "faizabad": "Ayodhya",
        "banaras": "Varanasi",
        "kashi": "Varanasi",
        "noida": "Gautam Buddha Nagar",
        "greater noida": "Gautam Buddha Nagar",
        "kanpur": "Kanpur Nagar",
    },
    "Haryana": {
        "gurgaon": "Gurugram",
    },
    "Gujarat": {
        "baroda": "Vadodara",
    },
    "Tamil Nadu": {
        "trichy": "Tiruchirappalli",
        "ooty": "Nilgiris",
        "madras": "Chennai",
    },
    "Kerala": {
        "trivandrum": "Thiruvananthapuram",
        "calicut": "Kozhikode",
        "cochin": "Ernakulam",
        "kochi": "Ernakulam",
        "alleppey": "Alappuzha",
        "trichur": "Thrissur",
        "palghat": "Palakkad",
        "quilon": "Kollam",
    },
    "Madhya Pradesh": {
        "hoshangabad": "Hoshangabad (Narmadapuram)",
        "narmadapuram": "Hoshangabad (Narmadapuram)",
    },
    "Puducherry": {
        "pondicherry": "Puducherry",
    },
    "Delhi": {
        "delhi": "New Delhi",
    }
}

# Build fast lookup indexes
_STATE_LOOKUP: dict[str, str] = {s.lower().strip(): s for s in INDIAN_DISTRICTS.keys()}

# Map state -> {normalized_district_term -> canonical_district_name}
_STATE_DISTRICT_INDEX: dict[str, dict[str, str]] = {}
# Map normalized_district_term -> set of states where it exists
_DISTRICT_TO_STATES_INDEX: dict[str, set[str]] = {}

for state, d_list in INDIAN_DISTRICTS.items():
    _STATE_DISTRICT_INDEX[state] = {}
    for d in d_list:
        clean_d = d.strip()
        low_d = clean_d.lower()
        _STATE_DISTRICT_INDEX[state][low_d] = clean_d
        
        # If district contains parenthetical alternate like "Ahmednagar (Ahilyanagar)"
        paren_match = re.match(r"^(.+?)\s*\((.+?)\)$", clean_d)
        if paren_match:
            main_part = paren_match.group(1).strip()
            alt_part = paren_match.group(2).strip()
            _STATE_DISTRICT_INDEX[state][main_part.lower()] = clean_d
            _STATE_DISTRICT_INDEX[state][alt_part.lower()] = clean_d
            
            _DISTRICT_TO_STATES_INDEX.setdefault(main_part.lower(), set()).add(state)
            _DISTRICT_TO_STATES_INDEX.setdefault(alt_part.lower(), set()).add(state)

        _DISTRICT_TO_STATES_INDEX.setdefault(low_d, set()).add(state)

    # Add common aliases for the state
    aliases = COMMON_DISTRICT_ALIASES.get(state, {})
    for alias_key, canon_val in aliases.items():
        _STATE_DISTRICT_INDEX[state][alias_key.lower()] = canon_val
        _DISTRICT_TO_STATES_INDEX.setdefault(alias_key.lower(), set()).add(state)


def get_canonical_state_name(state_name: Optional[str]) -> Optional[str]:
    """Returns official title-cased state name or None."""
    if not state_name or not isinstance(state_name, str):
        return None
    return _STATE_LOOKUP.get(state_name.strip().lower())


def get_districts_for_state(state_name: Optional[str]) -> list[str]:
    """Returns sorted list of verified district names for the given state/UT."""
    canonical = get_canonical_state_name(state_name)
    if not canonical:
        return []
    return sorted(INDIAN_DISTRICTS.get(canonical, []))


def is_valid_district_for_state(state_name: Optional[str], district_name: Optional[str]) -> bool:
    """Checks whether district_name is valid for state_name (case-insensitive)."""
    canonical_state = get_canonical_state_name(state_name)
    if not canonical_state or not district_name or not isinstance(district_name, str):
        return False
    return district_name.strip().lower() in _STATE_DISTRICT_INDEX[canonical_state]


def resolve_district_name(state_name: Optional[str], district_name: Optional[str]) -> Optional[str]:
    """
    Resolves district_name to its canonical name if valid for state_name,
    or None if invalid / not found.
    """
    canonical_state = get_canonical_state_name(state_name)
    if not canonical_state or not district_name or not isinstance(district_name, str):
        return None
    return _STATE_DISTRICT_INDEX[canonical_state].get(district_name.strip().lower())


def validate_state_district_match(
    state_name: Optional[str],
    district_name: Optional[str],
    field_name: str = "district",
    required: bool = False,
) -> Optional[str]:
    """
    Strictly validates that district belongs to the selected state.
    
    Rules:
    - If district is None/empty:
        - If required, raises ValueError
        - Otherwise returns None
    - If district is provided without state:
        - Raises ValueError ("State is required when district is provided")
    - If state is invalid:
        - Raises ValueError ("Invalid Indian state or union territory")
    - If district does not belong to the state:
        - Detects which state it actually belongs to (if any) and raises an informative error.
    - Returns the canonical district name upon successful validation.
    """
    if district_name is None:
        if required:
            raise ValueError(f"{field_name.capitalize()} cannot be null")
        return None

    if not isinstance(district_name, str):
        raise ValueError(f"{field_name.capitalize()} must be a string")

    d_clean = district_name.strip()
    if not d_clean:
        if required:
            raise ValueError(f"{field_name.capitalize()} cannot be empty or whitespace")
        return None

    # Check for disallowed placeholders
    d_lower = d_clean.lower()
    disallowed = {"string", "null", "none", "undefined", "test", "dummy", "n/a", "na"}
    if d_lower in disallowed:
        raise ValueError(f"{field_name.capitalize()} cannot be placeholder '{district_name}'")

    if not state_name or not str(state_name).strip():
        raise ValueError(f"State is required when {field_name} is provided")

    canonical_state = get_canonical_state_name(state_name)
    if not canonical_state:
        raise ValueError(f"Invalid Indian state or union territory: '{state_name}'")

    canonical_district = resolve_district_name(canonical_state, d_clean)
    if canonical_district:
        return canonical_district

    # Check if district belongs to another state to provide helpful, precise error message
    other_states = _DISTRICT_TO_STATES_INDEX.get(d_lower)
    if other_states:
        states_str = ", ".join(sorted(other_states))
        raise ValueError(
            f"District '{d_clean}' does not belong to state '{canonical_state}'. "
            f"It belongs to {states_str}."
        )

    raise ValueError(
        f"District '{d_clean}' is not a valid recognized district in '{canonical_state}'."
    )
