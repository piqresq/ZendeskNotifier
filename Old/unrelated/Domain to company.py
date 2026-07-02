import pandas as pd
import re
from datetime import datetime
import os


def separate_compound_words(name):
    """Separate compound words in a domain name."""
    # Common word components in tech/telecom company names
    common_words = [
        'tech', 'telecom', 'com', 'net', 'tel', 'communications', 'network',
        'solutions', 'systems', 'digital', 'global', 'cloud', 'technologies',
        'voice', 'data', 'soft', 'ware', 'services', 'media', 'connect',
        'wireless', 'mobile', 'phone', 'internet', 'web', 'host', 'broadband',
        'advisors', 'group', 'consultants', 'dynamics', 'unlimited', 'logic',
        'link', 'vision', 'works', 'labs', 'innovations', 'corp', 'enterprises',
        'info', 'technologies', 'consulting', 'it', 'savvy', 'spectrum', 'agent',
        'courier', 'mail', 'calls', 'fiber', 'office', 'unified', 'smart',
        'sip', 'voip', 'pbx', 'ip', 'uc'
    ]

    # Sort by length (longest first) to avoid partial matches
    common_words.sort(key=len, reverse=True)

    # Build regex pattern for word boundaries
    pattern = '|'.join(f'({word})' for word in common_words)

    # Initial splitting based on common telecom/tech words
    result = name.lower()
    matches = list(re.finditer(pattern, result))

    # Process from the end to avoid index issues when inserting spaces
    for match in reversed(matches):
        start, end = match.span()
        # Only add space if not at the beginning or end
        if start > 0 and end < len(result):
            result = result[:start] + ' ' + result[start:end] + ' ' + result[end:]
        elif start > 0:
            result = result[:start] + ' ' + result[start:]
        elif end < len(result):
            result = result[:end] + ' ' + result[end:]

    # Handle special cases with numbers
    result = re.sub(r'(\d+)([a-z])', r'\1 \2', result)
    result = re.sub(r'([a-z])(\d+)', r'\1 \2', result)

    # Clean up extra spaces
    result = re.sub(r'\s+', ' ', result).strip()

    # Handle special compound word patterns
    for word in ['ace tech', 'acc telecom', 'data bit', 'voip networks', 'ip itomy']:
        if word in result:
            parts = word.split()
            combined = ''.join(parts)
            if combined in result:
                result = result.replace(combined, word)

    return result


def domain_to_company_name(domain):
    """Convert a domain to a company name."""
    # Skip blank or non-string values
    if not isinstance(domain, str):
        return ""

    # Domains to preserve as-is (no conversion)
    preserve_domains = [
        'voip.com', 'pbx.net', 'sip.com', 'ip.com',
        'uc.com', 'telecom.com', 'tel.com'
    ]

    # Check if this is a domain we should preserve
    for preserved in preserve_domains:
        if domain.lower() == preserved:
            return domain

    # Remove TLD (.com, .net, etc.)
    company_name = re.sub(r'\.(com|net|org|co\.[a-z]{2}|[a-z]{2,})$', '', domain)

    # Remove subdomain (if any)
    company_name = re.sub(r'^www\.', '', company_name)

    # Handle special cases with hyphens
    company_name = company_name.replace('-', ' ')

    # Split by dots for multi-part domains
    parts = company_name.split('.')
    company_name = parts[0]

    # Separate compound words
    company_name = separate_compound_words(company_name)

    # Apply proper capitalization
    words = company_name.split()
    capitalized_words = []

    # Technical acronyms that should be all caps
    tech_acronyms = [
        'ip', 'voip', 'uc', 'pbx', 'sip', 'acc', 'it', 'iq',
        'vpn', 'lan', 'wan', 'isp', 'api', 'crm', 'erp', 'saas',
        'paas', 'iaas', 'sdwan', 'mpls', 'gsm', 'lte', 'wifi', 'aws'
    ]

    for word in words:
        # Special case handling for acronyms and initialisms
        if word.lower() in tech_acronyms:
            capitalized_words.append(word.upper())
        # Special case for camelCase or PascalCase
        elif re.search(r'[a-z][A-Z]', word):
            # Preserve existing capitalization for camelCase words
            capitalized_words.append(word)
        else:
            # Regular capitalization
            capitalized_words.append(word.capitalize())

    company_name = ' '.join(capitalized_words)

    # Special case handling for common prefixes
    company_name = re.sub(r'^Voip', 'VoIP', company_name)
    company_name = re.sub(r'^Ip', 'IP', company_name)
    company_name = re.sub(r'^Sip', 'SIP', company_name)
    company_name = re.sub(r'^Pbx', 'PBX', company_name)
    company_name = re.sub(r'^Uc', 'UC', company_name)

    # Specific company name overrides based on domain knowledge
    company_overrides = {
        'acctelecom': 'ACC Telecom',
        'acetechadvisors': 'Ace Tech Advisors',
        'bluip': 'BluIP',
        'ipitomy': 'IPitomy',
        'ipronetworks': 'iPro Networks',
        'ufone': 'UFone',
        'deltaone': 'deltaOne',
        'deltathree': 'deltathree',
        'inbtel': 'INB Telecom',
        'ezvoice': 'EZ Voice',
        'dstech1': 'DS Tech',
        'g9telecom': 'G9 Telecom',
        'freeje': 'FreeJe',
        'gphone': 'GPhone',
        'icall': 'iCall',
        'icomvoice': 'iCom Voice',
        'inaani': 'Inaani Communications',
        'pdsguam': 'PDS Guam',
        'sipprint': 'SIP Print',
        'sipstatus': 'SIP Status',
        'sippysoft': 'Sippy Software',
        'sipvine': 'SIP Vine',
        'soho66': 'Soho66',
        'tseyva': 'Tseyva',
        '2talk': '2Talk',
        '4stelecom': '4S Telecom',
        '1voip': '1-VoIP',
        '123': '123',
        'voiceanddata': 'Voice and Data',
        'clarityvoice': 'Clarity Voice',
        'broadbanddynamics': 'Broadband Dynamics',
        'voicehost': 'Voice Host',
        'cloudphone': 'Cloud Phone',
        'voicecom': 'Voice Communications',
        'databit': 'DataBit',
        'reinventtelecom': 'Reinvent Telecom',
        'touchtone': 'TouchTone',
        'voip': 'VoIP.com',
        'sip': 'SIP.com',
        'pbx': 'PBX Network',
        'voipnetworks': 'VoIP Networks',
        'voipsavvy': 'VoIP Savvy',
        'voipvoice': 'VoIP Voice',
        'voipunlimited': 'VoIP Unlimited',
        'voiplogic': 'VoIP Logic',
    }

    # Check if the exact domain name (without TLD) has an override
    if company_name.lower().replace(' ', '') in company_overrides:
        return company_overrides[company_name.lower().replace(' ', '')]

    return company_name


def process_excel_file():
    """Process the Excel file containing domains."""
    # Input and output file paths
    input_file_path = r"C:\Users\telte\Downloads\domains.xlsx"
    output_folder = os.path.dirname(input_file_path)

    try:
        # Read the Excel file
        print(f"Reading file: {input_file_path}")
        df = pd.read_excel(input_file_path)

        # Find the domain column
        domain_column = None
        for col in df.columns:
            if 'domain' in col.lower():
                domain_column = col
                break

        if domain_column is None:
            # If no column with 'domain' in its name, use the first column
            domain_column = df.columns[0]

        print(f"Using column '{domain_column}' for domain names")

        # Create a new column for company names
        df['Company Name'] = df[domain_column].apply(domain_to_company_name)

        # Generate output filename with timestamp
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        output_file_name = f"domains_converted_{timestamp}.xlsx"
        output_file_path = os.path.join(output_folder, output_file_name)

        # Save the dataframe to a new Excel file
        df.to_excel(output_file_path, index=False)

        print(f"Conversion completed. Output saved to: {output_file_path}")
        print(f"Processed {len(df)} domains")

        # Print some example conversions
        print("\nExample conversions:")
        sample_domains = [
            'acctelecom.com', 'acetechadvisors.com', 'voipnetworks.com',
            'bluip.com', 'clarityvoice.com', 'reinventtelecom.com',
            'voip.com', 'sippysoft.com', 'sipstatus.com'
        ]

        for domain in sample_domains:
            if domain in df[domain_column].values:
                idx = df[df[domain_column] == domain].index[0]
                print(f"{domain} -> {df.iloc[idx]['Company Name']}")
            else:
                # Demonstrate conversion even if not in the file
                print(f"{domain} -> {domain_to_company_name(domain)}")

        return output_file_path

    except Exception as e:
        print(f"Error processing file: {e}")
        return None


# Run the main function directly - no command line arguments needed
if __name__ == "__main__":
    process_excel_file()