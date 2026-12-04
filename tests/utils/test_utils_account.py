# pylint: disable=missing-docstring,line-too-long
import json

from hive.utils.account import safe_profile_metadata


def test_valid_account() -> None:
    raw_profile = {
        'name': 'Leonardo Da Vinci',
        'about': 'Renaissance man, vegetarian, inventor of the helicopter in 1512 and painter of the Mona Lisa.',
        'location': 'Florence',
        'website': 'http://www.davincilife.com/',
        'cover_image': 'https://steemitimages.com/0x0/https://pbs.twimg.com/profile_banners/816255358066946050/1483447009/1500x500',
        'profile_image': 'https://www.parhlo.com/wp-content/uploads/2016/01/tmp617041537745813506.jpg',
        'version': 2,
    }
    account = {'name': 'foo', 'posting_json_metadata': json.dumps({'profile': raw_profile})}

    safe_profile = safe_profile_metadata(account)
    expected = {key: value for key, value in raw_profile.items() if key != 'version'}
    expected.update(blacklist_description='', muted_list_description='')
    assert safe_profile == expected


def test_name_of_max_length_is_kept() -> None:
    name = 'NameOfExactlyFiftyChars' + 'x' * 27
    account = {'name': 'foo', 'posting_json_metadata': json.dumps({'profile': {'name': name, 'version': 2}})}

    assert len(name) == 50
    assert safe_profile_metadata(account)['name'] == name


def test_invalid_account() -> None:
    raw_profile = {
        'name': 'NameIsTooBigByOneChar' + 'x' * 30,
        'location': 'Florence\x00',
        'website': 'davincilife.com/',
        'cover_image': 'example.com/avatar.jpg',
        'profile_image': 'https://example.com/valid-url-but-longer-than-1024-chars' + 'x' * 1024,
    }
    ignore_prof = {
        'name': 'Ignore me -- missing version:2!',
    }
    account = {
        'name': 'foo',
        'json_metadata': json.dumps({'profile': raw_profile}),
        'posting_json_metadata': json.dumps({'profile': ignore_prof}),
    }

    safe_profile = safe_profile_metadata(account)
    assert safe_profile['name'] == 'NameIsTooBigByOneChar' + 'x' * 26 + '...'
    assert safe_profile['about'] == ''
    assert safe_profile['location'] == ''
    assert safe_profile['website'] == 'https://davincilife.com/'
    assert safe_profile['cover_image'] == ''
    assert safe_profile['profile_image'] == ''


def test_empty_website_stays_empty() -> None:
    account = {'name': 'foo', 'posting_json_metadata': json.dumps({'profile': {'website': '', 'version': 2}})}

    assert safe_profile_metadata(account)['website'] == ''
